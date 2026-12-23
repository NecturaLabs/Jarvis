//! Copies what the host kept in the terminal client's folders into its own, once (ADR 0062).
//!
//! Nothing there is written over, and nothing in the older folders changes. An entry is there whole or
//! not at all, for one that is there is never copied again.

use std::{
    fs::{self, FileTimes, Metadata, Permissions},
    io,
    os::unix::fs::{MetadataExt as _, PermissionsExt as _, symlink},
    path::{Path, PathBuf},
    time::Duration,
};

use jarvis_settings::folders::Folders;
use jarvis_system::folder::{self, Private};
use rustix::fs::{AtFlags, CWD, RenameFlags, Timespec, Timestamps, renameat_with, utimensat};
use serde::Deserialize;

use crate::{contract::CONTRACT, files::private_folder, trouble};

/// The folder that copies are made in, within the one they belong to.
const UNFINISHED: &str = ".migrating";

/// What moves, by `contracts/services.json`.
#[derive(Deserialize)]
pub(crate) struct Moves {
    /// The folder's older name and its own.
    from: String,
    to: String,
    /// What in the state folder is the terminal client's.
    clients: Vec<String>,
}

/// One of the host's folders: what it is, where it was and where it is.
struct Root {
    kind: &'static str,
    from: PathBuf,
    to: PathBuf,
    stays: &'static [String],
}

/// What was copied, or would be.
pub struct Migrated {
    /// Each as its folder and its name, such as `state/audit.jsonl`.
    pub copied: Vec<String>,
    /// What was there already, is a link or belongs to the terminal client.
    pub skipped: Vec<String>,
    /// What could not be copied, and why.
    pub failed: Vec<(String, String)>,
}

/// The older folders of the host, with what is in each.
pub struct Migration {
    roots: Vec<(Root, Vec<String>)>,
    /// The host's own folders for settings, state and what it can make again.
    pub to: [PathBuf; 3],
}

impl Migration {
    /// Looks at what is there. `None` when a folder or a name cannot be read.
    pub fn of(folders: &Folders, cache: &Path) -> Option<Self> {
        let moves = &CONTRACT.moves;
        let root = |kind, home: &Path, stays| Root {
            kind,
            from: home.join(&moves.from),
            to: home.join(&moves.to),
            stays,
        };
        let roots = [
            root("config", &folders.config, &[][..]),
            root("state", &folders.state, &moves.clients),
            root("cache", cache, &[][..]),
        ];
        let to = [&roots[0], &roots[1], &roots[2]].map(|root| root.to.clone());
        let named = roots.into_iter().map(|root| {
            let names = names(&root.from)?;
            Some((root, names))
        });
        Some(Self {
            roots: named.collect::<Option<_>>()?,
            to,
        })
    }

    /// Copies what the host does not have yet. With `only_looks` it copies nothing.
    pub fn run(&self, only_looks: bool) -> Migrated {
        let mut done = Migrated {
            copied: Vec::new(),
            skipped: Vec::new(),
            failed: Vec::new(),
        };
        for (root, names) in &self.roots {
            for name in names {
                let shown = format!("{}/{name}", root.kind);
                let from = root.from.join(name);
                let moves = !root.stays.contains(name) && !from.is_symlink();
                match moves.then(|| copy(&from, &root.to, name, only_looks)) {
                    None | Some(Ok(false)) => done.skipped.push(shown),
                    Some(Ok(true)) => done.copied.push(shown),
                    Some(Err(why)) => {
                        let why = trouble(&why, &from.to_string_lossy());
                        done.failed.push((shown, why));
                    }
                }
            }
            // It stays while another run copies.
            let _ = fs::remove_dir(root.to.join(UNFINISHED));
        }
        done
    }
}

/// The names in a folder, in their order. None without the folder.
fn names(folder: &Path) -> Option<Vec<String>> {
    if !folder.is_dir() {
        return Some(Vec::new());
    }
    let names = fs::read_dir(folder).ok()?;
    let names = names.map(|entry| entry.ok()?.file_name().into_string().ok());
    let mut names: Vec<_> = names.collect::<Option<_>>()?;
    names.sort_unstable();
    Some(names)
}

/// Copies `from` into the folder `into`, and returns whether it was not there.
fn copy(from: &Path, into: &Path, name: &str, only_looks: bool) -> io::Result<bool> {
    let to = into.join(name);
    match fs::symlink_metadata(&to) {
        Ok(_) => return Ok(false),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error),
    }
    if only_looks {
        return Ok(true);
    }
    let found = fs::symlink_metadata(from)?;
    if !found.is_dir() && !found.is_file() {
        return Ok(false);
    }
    private_folder(into)?;
    let unfinished = into.join(UNFINISHED);
    folder::make(&unfinished)?;
    // What a run left that was stopped. One that still copies holds its own.
    folder::sweep(&unfinished, "", Duration::ZERO);
    let work = Private::new(&unfinished, "")?;
    let new = work.path().join(name);
    copy_whole(from, &new, &found)?;
    if found.is_dir() {
        // One that nobody may write in cannot move.
        fs::set_permissions(&new, Permissions::from_mode(0o700))?;
    }
    match renameat_with(CWD, &new, CWD, &to, RenameFlags::NOREPLACE) {
        Err(rustix::io::Errno::EXIST) => Ok(false),
        moved => {
            moved?;
            fs::set_permissions(&to, found.permissions()).map(|()| true)
        }
    }
}

/// Copies a file or a folder with all in it, with its rights and its times. Links in it stay links.
fn copy_whole(from: &Path, to: &Path, found: &Metadata) -> io::Result<()> {
    if found.is_symlink() {
        symlink(fs::read_link(from)?, to)?;
        let at = |time: (i64, i64)| Timespec {
            tv_sec: time.0,
            tv_nsec: time.1,
        };
        let times = Timestamps {
            last_access: at((found.atime(), found.atime_nsec())),
            last_modification: at((found.mtime(), found.mtime_nsec())),
        };
        return Ok(utimensat(CWD, to, &times, AtFlags::SYMLINK_NOFOLLOW)?);
    }
    if found.is_dir() {
        folder::make(to)?;
        for entry in fs::read_dir(from)? {
            let entry = entry?;
            copy_whole(
                &entry.path(),
                &to.join(entry.file_name()),
                &entry.metadata()?,
            )?;
        }
    } else if found.is_file() {
        fs::copy(from, to)?;
    } else {
        let what = format!("{} is neither a file nor a folder", from.display());
        return Err(io::Error::other(what));
    }
    let new = fs::File::open(to)?;
    let times = FileTimes::new().set_accessed(found.accessed()?);
    new.set_times(times.set_modified(found.modified()?))?;
    new.set_permissions(found.permissions())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn folders(home: &Path) -> Folders {
        Folders {
            home: home.into(),
            config: home.join("config"),
            state: home.join("state"),
            data: home.join("data"),
        }
    }

    #[test]
    fn what_a_run_left_that_was_killed_goes_and_what_another_copies_stays() {
        let home = tempfile::tempdir().unwrap();
        let (old, new) = (
            home.path().join("state/jarvis"),
            home.path().join("state/jarvis-host"),
        );
        let unfinished = new.join(UNFINISHED);
        fs::create_dir_all(old.join("transcripts")).unwrap();
        fs::create_dir_all(unfinished.join("0123/job/transcripts")).unwrap();
        let other = Private::new(&unfinished, "").unwrap();
        let migration = Migration::of(&folders(home.path()), &home.path().join("cache")).unwrap();

        let done = migration.run(false);

        assert_eq!(done.copied, ["state/transcripts"]);
        assert!(other.path().exists() && !unfinished.join("0123").exists());
        drop(other);
        assert!(migration.run(false).copied.is_empty());
        assert!(!unfinished.exists());
    }

    #[test]
    fn what_came_there_meanwhile_is_not_written_over() {
        let home = tempfile::tempdir().unwrap();
        let (old, new) = (home.path().join("old"), home.path().join("new"));
        fs::write(&old, "old").unwrap();
        fs::create_dir(&new).unwrap();
        // A link to nothing is there, too.
        symlink("nowhere", new.join("it")).unwrap();
        assert!(!copy(&old, &new, "it", false).unwrap());
        assert_eq!(fs::read_link(new.join("it")).unwrap(), Path::new("nowhere"));
        assert!(copy(&old, &new, "other", false).unwrap());
        assert_eq!(fs::read_to_string(new.join("other")).unwrap(), "old");
    }

    #[test]
    fn a_look_changes_nothing() {
        let home = tempfile::tempdir().unwrap();
        fs::create_dir_all(home.path().join("config/jarvis/skills")).unwrap();
        let migration = Migration::of(&folders(home.path()), &home.path().join("cache")).unwrap();
        assert_eq!(migration.run(true).copied, ["config/skills"]);
        assert!(!home.path().join("config/jarvis-host").exists());
    }
}
