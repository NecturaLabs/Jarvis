//! Brings a commit of a repository into a new folder, judges it there, and puts it in the place of
//! the one that was used until then.

use std::{
    cell::Cell,
    ffi::OsStr,
    fs::{self, DirBuilder},
    io,
    os::{
        fd::OwnedFd,
        unix::{ffi::OsStrExt as _, fs::DirBuilderExt as _},
    },
    path::{Path, PathBuf},
};

use jarvis_system::folder::Private;
use jarvis_tools_guides::{
    market::{self, Market, Source},
    opened::{self, Unread},
};
use rustix::{
    fs::{AtFlags, CWD, Dir, FileType, Mode, fchmod, fstat, statat},
    io::Errno,
};

use super::{
    KNOWS, NEW, Trouble, because,
    change::Delta,
    git::{Git, How, Said, empty_tree},
    is_folder, say, start_of,
};
use crate::python::{reason, trouble};

/// What others may do to a file.
const OTHERS_WRITE: u32 = 0o022;

/// A commit in a folder of its own beside where it goes. It goes with this, unless it was put in its
/// place.
pub struct Fresh {
    beside: Private,
    pub commit: String,
    history: History,
}

impl Fresh {
    pub fn path(&self) -> PathBuf {
        new_in(&self.beside)
    }
}

fn new_in(beside: &Private) -> PathBuf {
    beside.path().join("new")
}

/// The commits that are not on the branch, with why.
type Off = Vec<(String, String)>;

/// What came of looking for a commit that may be used.
pub struct Fetched {
    pub fresh: Option<Fresh>,
    pub off: Off,
}

/// Which repository is brought, and how.
pub struct Wants<'a> {
    pub address: &'a str,
    /// The folder it goes into.
    pub within: &'a Path,
    /// Whether it must be a marketplace.
    pub market: bool,
    pub most_bytes: u64,
}

/// How much of a repository's history was fetched. It is counted for all commits that are asked
/// about, so that one clone never fetches more than the most.
struct History {
    /// The clone's newest commit.
    tip: String,
    commits: u32,
}

impl History {
    /// Whether `commit` is `tip` or one before it. More of the history is fetched until that is
    /// clear.
    ///
    /// # Errors
    ///
    /// `OffBranch` when it is not. Otherwise that cannot be told.
    fn holds(
        &mut self,
        git: &mut Git<'_>,
        folder: &Path,
        commit: &str,
        tip: &str,
        too_big: &dyn Fn() -> bool,
    ) -> Result<(), Trouble> {
        let limits = &KNOWS.limits;
        let local = How {
            local: true,
            ..How::default()
        };
        let named = ("commit", start_of(commit));
        while git.run(folder, &["cat-file", "-e", commit], local)?.code != 0 {
            let args = ["rev-parse", "--is-shallow-repository"];
            if git.read(folder, &args, How::default())? != "true" {
                return Err(Trouble::OffBranch(say("pushed_away", &[named])));
            }
            if self.commits >= limits.most_history {
                let limit = limits.most_history.to_string();
                return Err(because("too_far", &[named, ("limit", &limit)]));
            }
            let more = limits.more_history.to_string();
            let mut args = vec!["fetch", "--deepen", &more];
            args.extend(KNOWS.git.deepen.iter().map(String::as_str));
            let how = How {
                far: true,
                too_big: Some(too_big),
                ..How::default()
            };
            git.read(folder, &args, how)?;
            self.commits += limits.more_history;
        }
        let args = ["merge-base", "--is-ancestor", commit, tip];
        match git.run(folder, &args, local)?.code {
            0 => Ok(()),
            1 => Err(Trouble::OffBranch(say("off_branch", &[named]))),
            code => {
                let about = [named, ("code", &code.to_string())];
                Err(because("merge_base", &about))
            }
        }
    }
}

/// Brings the first of `commits` that is on the branch, or the newest one when none is named.
///
/// The files are only written once a commit is chosen, and each as it is in the repository: the
/// attributes that a repository gives them could have Git write another text than it compares.
///
/// # Errors
///
/// Git failed, what came is not to be used, or none could be told to be on the branch.
pub fn fetch(git: &mut Git<'_>, wants: &Wants<'_>, commits: &[String]) -> Result<Fetched, Trouble> {
    prepare(wants.within)?;
    let beside = Private::new(wants.within, NEW).map_err(|why| of(&why, wants.within))?;
    let folder = new_in(&beside);
    let too_big = watch(&folder, wants.most_bytes);
    let made = brought(git, wants, commits, &folder, &too_big);
    if !matches!(made, Err(Trouble::Stopped)) && too_big() {
        return Err(big(wants.most_bytes));
    }
    let (chosen, history, off) = made?;
    let Some(commit) = chosen else {
        return Ok(Fetched { fresh: None, off });
    };
    only_yours(&folder)?;
    if wants.market {
        market::read_at(beside.path(), &["new"]).map_err(|why| match why {
            Unread::Missing => because("no_marketplace", &[]),
            Unread::Because(why) => Trouble::Because(why),
        })?;
    }
    let fresh = Some(Fresh {
        beside,
        commit,
        history,
    });
    Ok(Fetched { fresh, off })
}

type Brought = (Option<String>, History, Off);

fn brought(
    git: &mut Git<'_>,
    wants: &Wants<'_>,
    commits: &[String],
    folder: &Path,
    too_big: &dyn Fn() -> bool,
) -> Result<Brought, Trouble> {
    let far = How {
        far: true,
        too_big: Some(too_big),
        ..How::default()
    };
    let depth = match commits {
        [] => 1,
        _ => KNOWS.limits.first_history,
    };
    let (depth_text, to) = (depth.to_string(), folder.to_string_lossy());
    let mut args = vec!["clone", "--depth", &depth_text];
    args.extend(KNOWS.git.clone.iter().map(String::as_str));
    args.extend(["--", wants.address, &to]);
    git.read(wants.within, &args, far)?;
    let (tip, _) = git.head(folder)?;
    let mut history = History {
        tip: tip.clone(),
        commits: depth,
    };
    let (chosen, off) = match commits {
        [] => (Some(tip), Vec::new()),
        _ => pick(git, folder, commits, &mut history, too_big)?,
    };
    if let Some(commit) = &chosen {
        count(git, folder, commit, too_big)?;
        let how = How {
            attributes: Some(empty_tree(commit)),
            ..far
        };
        git.read(
            folder,
            &["checkout", "--quiet", "--detach", commit, "--"],
            how,
        )?;
    }
    Ok((chosen, history, off))
}

/// Checks that a commit does not hold too many files, before Git lists them all in memory: a small
/// repository can name one folder in others again and again.
fn count(
    git: &mut Git<'_>,
    folder: &Path,
    commit: &str,
    too_big: &dyn Fn() -> bool,
) -> Result<(), Trouble> {
    let mut args: Vec<_> = KNOWS.git.files.iter().map(String::as_str).collect();
    args.push(commit);
    let how = How {
        too_big: Some(too_big),
        ..How::default()
    };
    let said = git.read_start(folder, &args, how)?;
    let limit = KNOWS.limits.files;
    match said.text.lines().count() > limit {
        true => Err(because("too_many", &[("limit", &limit.to_string())])),
        false => Ok(()),
    }
}

/// The first of `commits` that is on the branch, and those that are not. One that cannot be told
/// is passed over, and is an error when none can be used.
fn pick(
    git: &mut Git<'_>,
    folder: &Path,
    commits: &[String],
    history: &mut History,
    too_big: &dyn Fn() -> bool,
) -> Result<(Option<String>, Off), Trouble> {
    let tip = history.tip.clone();
    let mut off = Vec::new();
    let mut failed = None;
    for commit in commits {
        let held = match *commit == tip {
            true => Ok(()),
            false => history.holds(git, folder, commit, &tip, too_big),
        };
        match held {
            Ok(()) => return Ok((Some(commit.clone()), off)),
            Err(Trouble::Stopped) => return Err(Trouble::Stopped),
            Err(Trouble::OffBranch(why)) => off.push((commit.clone(), why)),
            Err(why) => failed = failed.or(Some(why)),
        }
    }
    failed.map_or(Ok((None, off)), Err)
}

/// Checks that a new commit builds on the one that is used, which lies in `folder`.
///
/// # Errors
///
/// It does not, or that cannot be told.
pub fn builds_on(
    git: &mut Git<'_>,
    fresh: &mut Fresh,
    folder: &Path,
    before: &str,
    most_bytes: u64,
) -> Result<(), Trouble> {
    let path = fresh.path();
    let too_big = || bytes(&path) > most_bytes;
    let after = fresh.commit.clone();
    let held = fresh.history.holds(git, &path, before, &after, &too_big);
    held.map_err(|why| match why {
        Trouble::OffBranch(_) => {
            let (limit, folder) = (
                KNOWS.limits.most_history.to_string(),
                folder.to_string_lossy(),
            );
            let about = [("commit", start_of(before)), ("limit", &limit)];
            because("rewritten", &[&about[..], &[("folder", &folder)]].concat())
        }
        why => why,
    })
}

/// What changes from the commit `before` in `folder` to the new one. Everything is new without one.
pub fn delta(
    git: &mut Git<'_>,
    fresh: &Fresh,
    folder: &Path,
    before: &str,
    most_bytes: u64,
) -> Result<Delta, Trouble> {
    let base = base(before, &fresh.commit);
    let args = [
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        base,
        &fresh.commit,
        "--",
    ];
    let said = compared(git, fresh, &args, most_bytes)?;
    if !said.is_whole {
        return Err(because("git_endless", &[("command", args[0])]));
    }
    let names = said.text.split('\0').filter(|name| !name.is_empty());
    let mut files: Vec<_> = names.map(str::to_owned).collect();
    files.sort_unstable();
    let guides = files
        .iter()
        .filter(|name| is_guide(name))
        .cloned()
        .collect();
    let known = sources(folder);
    let new = sources(&fresh.path()).into_iter();
    let new = new.filter(|source| !known.contains(source));
    let mut sources: Vec<_> = new.map(|(_, address)| address).collect();
    sources.sort_unstable();
    sources.dedup();
    Ok(Delta {
        files,
        guides,
        sources,
    })
}

/// What Git says of the difference between two commits, or the start of it. It fetches what it needs
/// and the clone left out, until that is too large.
pub fn compared(
    git: &mut Git<'_>,
    fresh: &Fresh,
    args: &[&str],
    most_bytes: u64,
) -> Result<Said, Trouble> {
    let path = fresh.path();
    let too_big = watch(&path, most_bytes);
    let how = How {
        too_big: Some(&too_big),
        ..How::default()
    };
    let said = git.read_start(&path, args, how);
    if !matches!(said, Err(Trouble::Stopped)) && too_big() {
        return Err(big(most_bytes));
    }
    said
}

/// Says whether a folder is or was larger than `most_bytes`. Git takes away what it made when it is
/// stopped.
fn watch(folder: &Path, most_bytes: u64) -> impl Fn() -> bool {
    let was_big = Cell::new(false);
    move || {
        was_big.set(was_big.get() || bytes(folder) > most_bytes);
        was_big.get()
    }
}

fn big(most_bytes: u64) -> Trouble {
    because("too_big", &[("limit", &(most_bytes >> 20).to_string())])
}

/// What a commit is compared with.
pub fn base<'a>(before: &'a str, commit: &str) -> &'a str {
    match before {
        "" => empty_tree(commit),
        before => before,
    }
}

/// Whether the file at this path in a repository is read as a guide.
fn is_guide(path: &str) -> bool {
    let Some((above, name)) = path
        .strip_suffix("/SKILL.md")
        .and_then(|guide| guide.rsplit_once('/'))
    else {
        return false;
    };
    let within = above.strip_suffix("skills");
    !name.is_empty()
        && within.is_some_and(|within| {
            within.is_empty() || (within.ends_with('/') && !within.contains('\n'))
        })
}

/// The plugins of the marketplace in a folder that have a repository of their own, with its address.
fn sources(folder: &Path) -> Vec<(String, String)> {
    let entries = read_market(folder).map(|market| market.entries);
    let entries = entries.into_iter().flatten();
    entries
        .filter_map(|entry| match entry.source {
            Source::Repository { address, .. } => Some((entry.name, address)),
            Source::Folder(_) => None,
        })
        .collect()
}

fn read_market(folder: &Path) -> Option<Market> {
    market::read_at(folder.parent()?, &[folder.file_name()?.to_str()?]).ok()
}

/// Where the repository in `folder` stays after another took its place, until the next does.
fn old_of(folder: &Path) -> PathBuf {
    let name = folder.file_name().unwrap_or_default().to_string_lossy();
    folder.with_file_name(format!(".{name}.old"))
}

/// Puts a new repository into its place, where none is.
pub fn place(folder: &Path, fresh: &Fresh) -> Result<(), Trouble> {
    fs::rename(fresh.path(), folder).map_err(|why| of(&why, folder))
}

/// Puts a new repository into the place of the one in `folder`.
///
/// That one stays beside it until the next swap, so a program that opened it before reads it to the
/// end. Ending between the last two steps leaves none in the place, and [`super::recover`] puts the
/// old one back.
pub fn swap(folder: &Path, fresh: &Fresh) -> Result<(), Trouble> {
    let old = old_of(folder);
    put_away(&old, &fresh.beside, "older").map_err(|why| of(&why, &old))?;
    fs::rename(folder, &old).map_err(|why| of(&why, folder))?;
    place(folder, fresh).inspect_err(|_| {
        let _ = fs::rename(&old, folder);
    })
}

/// Removes a repository that no plugin needs. It is gone at once, and its files after that.
pub fn discard(folder: &Path) -> Result<(), Trouble> {
    let Some(within) = folder.parent().filter(|within| is_folder(within)) else {
        return Ok(());
    };
    let beside = Private::new(within, NEW).map_err(|why| of(&why, within))?;
    // The old one first: without the other it would be put back.
    let old = old_of(folder);
    put_away(&old, &beside, "older").map_err(|why| of(&why, &old))?;
    put_away(folder, &beside, "gone").map_err(|why| of(&why, folder))
}

/// Moves a folder, if it is there, to where it goes with the private one.
fn put_away(folder: &Path, beside: &Private, name: &str) -> io::Result<()> {
    match fs::rename(folder, beside.path().join(name)) {
        Err(why) if why.kind() == io::ErrorKind::NotFound => Ok(()),
        moved => moved,
    }
}

/// Makes the folder `kind` in the plugins' folder, which only the user may change.
///
/// # Errors
///
/// One of the two is a link or cannot be used.
pub fn prepare(kind: &Path) -> Result<(), Trouble> {
    let root = kind.parent().unwrap_or(kind);
    if let Some(data) = root.parent() {
        fs::create_dir_all(data).map_err(|why| of(&why, data))?;
    }
    for folder in [root, kind] {
        let shown = folder.to_string_lossy();
        if folder.is_symlink() {
            return Err(because("link", &[("folder", &shown)]));
        }
        match DirBuilder::new().mode(0o700).create(folder) {
            Err(why) if why.kind() != io::ErrorKind::AlreadyExists => return Err(of(&why, folder)),
            _ => {}
        }
        let kept = opened::open_folder(CWD, folder).and_then(|folder| narrow(&folder));
        kept.map_err(|why| {
            let why = reason(&why.into());
            because("no_folder", &[("folder", &shown), ("why", &why)])
        })?;
    }
    Ok(())
}

/// Takes the right to write away from others, in all that a folder holds, whatever Git was told to
/// give them: what others can change is never read. No link is followed.
fn only_yours(folder: &Path) -> Result<(), Trouble> {
    let open = opened::open_folder(CWD, folder).map_err(|why| of(&why.into(), folder))?;
    narrow_all(&open, 0)
}

fn narrow_all(folder: &OwnedFd, deep: usize) -> Result<(), Trouble> {
    let limit = KNOWS.limits.nested_folders;
    if deep > limit {
        return Err(because("too_deep", &[("limit", &limit.to_string())]));
    }
    let all = Dir::read_from(folder).map_err(|why| Trouble::from(io::Error::from(why)))?;
    let names: Result<Vec<_>, _> = all
        .map(|one| one.map(|one| one.file_name().to_owned()))
        .collect();
    let names = names.map_err(|why| Trouble::from(io::Error::from(why)))?;
    for name in names {
        if matches!(name.as_bytes(), b"." | b"..") {
            continue;
        }
        let path = OsStr::from_bytes(name.as_bytes());
        let named = |why: Errno| of(&why.into(), Path::new(path));
        let found = statat(folder, &name, AtFlags::SYMLINK_NOFOLLOW).map_err(named)?;
        match FileType::from_raw_mode(found.st_mode) {
            FileType::Directory => {
                let inner = opened::open_folder(folder, path).map_err(named)?;
                narrow_all(&inner, deep + 1)?;
            }
            FileType::RegularFile if found.st_mode & OTHERS_WRITE != 0 => {
                let file = opened::open_file(folder, path).map_err(named)?;
                narrow(&file).map_err(named)?;
            }
            _ => {}
        }
    }
    narrow(folder).map_err(|why| io::Error::from(why).into())
}

fn narrow(open: &OwnedFd) -> Result<(), Errno> {
    let mode = fstat(open)?.st_mode;
    match mode & OTHERS_WRITE {
        0 => Ok(()),
        _ => fchmod(open, Mode::from_raw_mode(mode & 0o7777 & !OTHERS_WRITE)),
    }
}

/// How large all files in a folder are together. No link is followed.
fn bytes(folder: &Path) -> u64 {
    let mut bytes = 0;
    let mut ahead = vec![folder.to_owned()];
    while let Some(folder) = ahead.pop() {
        for one in fs::read_dir(folder).into_iter().flatten().flatten() {
            match one.metadata() {
                Ok(found) if found.is_dir() => ahead.push(one.path()),
                Ok(found) => bytes += found.len(),
                Err(_) => {} // Git took it away meanwhile
            }
        }
    }
    bytes
}

/// What the system said about a file.
fn of(why: &io::Error, path: &Path) -> Trouble {
    Trouble::Because(trouble(why, &path.to_string_lossy()))
}

#[cfg(test)]
mod tests {
    use std::{fs::Permissions, os::unix::fs::PermissionsExt as _};

    use super::*;

    #[test]
    fn only_what_is_read_is_a_guide() {
        for path in ["skills/a/SKILL.md", "plugins/tidy/skills/a/SKILL.md"] {
            assert!(is_guide(path), "{path}");
        }
        for path in [
            "skills/a/README.md",
            "skills/SKILL.md",
            "skills/a/b/SKILL.md",
            "hooks/skills/a/skill.md",
            "myskills/a/SKILL.md",
            "SKILL.md",
            "a\nb/skills/a/SKILL.md",
        ] {
            assert!(!is_guide(path), "{path:?}");
        }
    }

    #[test]
    fn others_lose_the_right_to_write_and_no_link_is_followed() {
        let home = tempfile::tempdir().unwrap();
        let at = |name: &str| home.path().join(name);
        fs::create_dir_all(at("repo/in")).unwrap();
        for name in ["repo/in/file", "theirs"] {
            fs::write(at(name), "").unwrap();
            fs::set_permissions(at(name), Permissions::from_mode(0o666)).unwrap();
        }
        fs::set_permissions(at("repo/in"), Permissions::from_mode(0o777)).unwrap();
        std::os::unix::fs::symlink(at("theirs"), at("repo/in/link")).unwrap();
        only_yours(&at("repo")).unwrap();
        let rights = |name| fs::metadata(at(name)).unwrap().permissions().mode() & 0o777;
        assert_eq!(
            ["repo/in", "repo/in/file", "theirs"].map(rights),
            [0o755, 0o644, 0o666]
        );
    }

    #[test]
    fn folders_nested_without_end_are_refused() {
        let home = tempfile::tempdir().unwrap();
        let deep = |folders: usize| home.path().join(vec!["d"; folders].join("/"));
        let limit = KNOWS.limits.nested_folders;
        fs::create_dir_all(deep(limit)).unwrap();
        only_yours(home.path()).unwrap();
        fs::create_dir_all(deep(limit + 1)).unwrap();
        assert!(only_yours(home.path()).is_err());
    }
}
