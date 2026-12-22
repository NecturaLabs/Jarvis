//! What a project's sandbox shows of the disk: the project, git's own settings in it for reading only,
//! and the folders of the user's tools.
//!
//! `bwrap` is given each as an open file. A command that still runs in a folder above can put a link at
//! any name, and a mount by name would follow it.

use std::{
    collections::HashSet,
    ffi::{OsStr, OsString},
    os::fd::{AsFd, AsRawFd, OwnedFd},
    path::{Component, Path, PathBuf},
};

use jarvis_system::file::open_folder;
use rustix::{
    fs::{FileType, Mode, OFlags, fstat, openat},
    io::Errno,
};

use crate::{
    boundary::Boundary,
    facts::CODING,
    files::{itself, kind},
};

/// `bwrap`'s options that mount what is open, and the open files that they name by number. A command
/// gets no other: it could reach around the read-only parts through one.
#[derive(Default)]
pub struct Mounts {
    pub options: Vec<OsString>,
    pub given: Vec<OwnedFd>,
}

impl Mounts {
    /// Mounts what `open` is at `path`. It is still to be given.
    fn add(&mut self, how: &str, open: &OwnedFd, path: &Path) {
        let number = open.as_raw_fd().to_string();
        self.options
            .extend([how.into(), number.into(), path.into()]);
    }

    fn give(&mut self, how: &str, open: OwnedFd, path: &Path) {
        self.add(how, &open, path);
        self.given.push(open);
    }

    /// The project's folder, already open, for writing in. Its git folder is mounted onto itself, so
    /// that it cannot be renamed or replaced, and what in it can make git run a program is mounted
    /// read-only over that, also for each submodule and worktree. Objects, refs and the index can
    /// still be written.
    pub fn project(&mut self, open: OwnedFd, folder: &Path) -> Result<(), Errno> {
        self.add("--bind-fd", &open, folder);
        let git = inner(&open, OsStr::new(".git"), FileType::Directory);
        self.given.push(open);
        // Without a folder there is no repository, or a worktree whose `.git` file leads elsewhere.
        let Some(git) = git? else { return Ok(()) };
        let path = folder.join(".git");
        self.add("--bind-fd", &git, &path);
        self.guard(&git, &path, true)?;
        let mut waiting = repositories(&git, &path)?;
        self.given.push(git);
        while let Some(found) = waiting.pop() {
            match found.what {
                What::Worktree => self.guard(&found.open, &found.path, false)?,
                What::Module => {
                    self.guard(&found.open, &found.path, false)?;
                    waiting.extend(repositories(&found.open, &found.path)?);
                }
                What::Holder => waiting.extend(modules(&found.open, &found.path)?),
            }
        }
        Ok(())
    }

    /// What in the git folder `git` can make git run a program. A folder that is missing in the
    /// `main` one gets an empty one in its place, so that a command cannot make it.
    fn guard(&mut self, git: &OwnedFd, path: &Path, main: bool) -> Result<(), Errno> {
        for name in &CODING.git.files {
            if let Some(file) = inner(git, OsStr::new(name), FileType::RegularFile)? {
                self.give("--ro-bind-fd", file, &path.join(name));
            }
        }
        for name in &CODING.git.folders {
            let at = path.join(name);
            if let Some(folder) = inner(git, OsStr::new(name), FileType::Directory)? {
                self.give("--ro-bind-fd", folder, &at);
            } else if main && !is_there(git, name)? {
                self.options.extend([
                    "--tmpfs".into(),
                    at.clone().into(),
                    "--remount-ro".into(),
                    at.into(),
                ]);
            }
        }
        Ok(())
    }

    /// The folders of the user's tools that are there, for reading. One that leads through a link that
    /// a command could have made is left out. Returns those that are shown.
    pub fn tools(
        &mut self,
        tools: &[PathBuf],
        boundary: &Boundary,
        left_out: impl Fn(Errno),
    ) -> Result<Vec<PathBuf>, Errno> {
        let mut seen = HashSet::new();
        let mut shown = Vec::new();
        for tool in tools {
            if !tool.is_dir() || !seen.insert(tool) {
                continue;
            }
            match followed(tool, boundary).and_then(|folder| open_folder(&folder)) {
                Ok(folder) => {
                    self.give("--ro-bind-fd", folder, tool);
                    shown.push(tool.clone());
                }
                Err(error @ (Errno::MFILE | Errno::NFILE)) => return Err(error),
                Err(error) => left_out(error),
            }
        }
        Ok(shown)
    }
}

/// A folder in a repository that may hold git settings of its own.
struct Found {
    what: What,
    path: PathBuf,
    open: OwnedFd,
}

enum What {
    Worktree,
    /// A submodule's repository. It may have its own.
    Module,
    /// A submodule's name may hold slashes: `modules/a/b`.
    Holder,
}

/// The git folders right inside `git`: its worktrees' and its submodules'.
fn repositories(git: &OwnedFd, path: &Path) -> Result<Vec<Found>, Errno> {
    let mut found = Vec::new();
    if let Some(worktrees) = inner(git, OsStr::new("worktrees"), FileType::Directory)? {
        for (name, open) in folders(&worktrees)? {
            if is_git(&open)? {
                found.push(Found {
                    what: What::Worktree,
                    path: path.join("worktrees").join(name),
                    open,
                });
            }
        }
    }
    if let Some(open) = inner(git, OsStr::new("modules"), FileType::Directory)? {
        found.push(Found {
            what: What::Holder,
            path: path.join("modules"),
            open,
        });
    }
    Ok(found)
}

fn modules(holder: &OwnedFd, path: &Path) -> Result<Vec<Found>, Errno> {
    let mut found = Vec::new();
    for (name, open) in folders(holder)? {
        let what = if is_git(&open)? {
            What::Module
        } else {
            What::Holder
        };
        found.push(Found {
            what,
            path: path.join(name),
            open,
        });
    }
    Ok(found)
}

/// Opens a name in an open folder, or nothing when it is missing or no such `kind`. It is only named
/// to `bwrap`: a pipe is not waited for, and a link is itself.
fn inner(folder: &OwnedFd, name: &OsStr, wanted: FileType) -> Result<Option<OwnedFd>, Errno> {
    let flags = OFlags::PATH | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let open = match openat(folder, name, flags, Mode::empty()) {
        Ok(open) => open,
        Err(Errno::NOENT) => return Ok(None),
        Err(error) => return Err(error),
    };
    Ok((kind(&fstat(&open)?) == wanted).then_some(open))
}

/// Every folder in an open folder.
fn folders(at: &OwnedFd) -> Result<Vec<(OsString, OwnedFd)>, Errno> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC;
    let listed = openat(at, ".", flags, Mode::empty())?;
    let (names, _) = crate::files::entries(listed.as_fd(), usize::MAX)
        .map_err(|error| Errno::from_io_error(&error).unwrap_or(Errno::IO))?;
    let mut found = Vec::new();
    for (name, _) in names {
        if let Some(open) = inner(at, &name, FileType::Directory)? {
            found.push((name, open));
        }
    }
    Ok(found)
}

fn is_there(folder: &OwnedFd, name: &str) -> Result<bool, Errno> {
    match itself(folder, OsStr::new(name)) {
        Ok(_) => Ok(true),
        Err(Errno::NOENT) => Ok(false),
        Err(error) => Err(error),
    }
}

/// Whether git takes an open folder for one of its own. `HEAD` may be a link.
fn is_git(folder: &OwnedFd) -> Result<bool, Errno> {
    match itself(folder, OsStr::new("HEAD")) {
        Ok(head) => Ok(matches!(
            kind(&head),
            FileType::RegularFile | FileType::Symlink
        )),
        Err(Errno::NOENT) => Ok(false),
        Err(error) => Err(error),
    }
}

/// Where `path` leads through the user's own links, such as a tool manager's. A link that a command
/// could have put there stays in it, and [`open_folder`] refuses it.
fn followed(path: &Path, boundary: &Boundary) -> Result<PathBuf, Errno> {
    let mut names: Vec<OsString> = path.iter().skip(1).map(OsStr::to_owned).collect();
    names.reverse();
    let (mut at, mut links) = (PathBuf::from("/"), 0);
    while let Some(name) = names.pop() {
        if name == ".." {
            at.pop();
            continue;
        }
        at.push(name);
        if links == CODING.most_links || !at.is_symlink() || could_be_planted(&at, boundary) {
            continue;
        }
        let target = at
            .read_link()
            .map_err(|error| Errno::from_io_error(&error).unwrap_or(Errno::IO))?;
        at.pop();
        if target.is_absolute() {
            at = "/".into();
        }
        let parts = target.components().rev();
        names.extend(parts.filter_map(|part| match part {
            Component::Normal(_) | Component::ParentDir => Some(part.as_os_str().to_owned()),
            _ => None,
        }));
        links += 1;
    }
    Ok(at)
}

/// Whether some command may write at `path`: every one gets a folder of a write root. That folder is
/// never a hidden one, but in the workspace; what is in it may well be.
fn could_be_planted(path: &Path, boundary: &Boundary) -> bool {
    boundary.write_roots.iter().any(|root| {
        path.strip_prefix(root).is_ok_and(|below| {
            let first = below.iter().next();
            let hidden = first.is_some_and(|name| name.as_encoded_bytes().starts_with(b"."));
            boundary.workspace.as_ref() == Some(root) || !hidden
        })
    })
}
