//! Folders and files opened one name at a time, each checked through what was opened, so that a link or a
//! file put in its place since is neither followed nor read.

use std::{
    collections::BTreeSet,
    ffi::{OsStr, OsString},
    fs::File,
    io::{self, Read as _},
    os::{
        fd::{AsFd, OwnedFd},
        unix::ffi::OsStrExt as _,
    },
    path::Path,
};

use rustix::{
    fs::{AtFlags, CWD, Dir, FileType, Mode, OFlags, Stat, fstat, openat, statat},
    io::Errno,
    process::getuid,
};

use crate::{facts::say, text::Name};

/// Why something is not read.
#[derive(Debug, PartialEq, Eq)]
pub enum Unread {
    Missing,
    /// In the words that `jarvisctl doctor` has for it.
    Because(String),
}

const FOLDER: OFlags = OFlags::RDONLY
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);
/// It never waits for a pipe.
const FILE: OFlags = OFlags::RDONLY
    .union(OFlags::NOFOLLOW)
    .union(OFlags::NONBLOCK)
    .union(OFlags::NOCTTY)
    .union(OFlags::CLOEXEC);

/// Whether something is `owner`'s, and nobody else may write to it.
pub fn is_only(owner: u32, found: &Stat) -> bool {
    found.st_uid == owner && found.st_mode & 0o022 == 0
}

pub fn is_yours_alone(found: &Stat) -> bool {
    is_only(getuid().as_raw(), found)
}

pub fn is_folder(found: &Stat) -> bool {
    FileType::from_raw_mode(found.st_mode) == FileType::Directory
}

pub fn is_file(found: &Stat) -> bool {
    FileType::from_raw_mode(found.st_mode) == FileType::RegularFile
}

/// Opens a folder, which must not be a link.
pub fn open_folder(at: impl AsFd, name: impl AsRef<OsStr>) -> Result<OwnedFd, Errno> {
    openat(at, name.as_ref(), FOLDER, Mode::empty())
}

/// Opens a file to read, which must not be a link. It may be anything but a link still.
pub fn open_file(at: impl AsFd, name: impl AsRef<OsStr>) -> Result<OwnedFd, Errno> {
    openat(at, name.as_ref(), FILE, Mode::empty())
}

/// Opens the folder `root`. A link above it is followed, and it may be none itself.
pub fn open_root(root: &Path) -> Result<OwnedFd, Unread> {
    yours(CWD, root.as_os_str())
}

/// Opens the folder that `parts` lead to from the open folder `at`. Each of them must be a folder of the
/// user's own that nobody else may write to.
pub fn descend(at: &OwnedFd, parts: &[impl AsRef<OsStr>]) -> Result<OwnedFd, Unread> {
    let cannot = |error: io::Error| Unread::Because(error.to_string());
    let mut open = at.try_clone().map_err(cannot)?;
    for part in parts {
        open = yours(&open, part.as_ref())?;
    }
    Ok(open)
}

fn yours(at: impl AsFd, name: &OsStr) -> Result<OwnedFd, Unread> {
    let shown = name.to_string_lossy();
    let because =
        |what, why: &str| Unread::Because(say("plugins", what, &[("name", &shown), ("why", why)]));
    let folder = open_folder(at, name).map_err(|error| match error {
        Errno::NOENT => Unread::Missing,
        Errno::LOOP => because("folder_link", ""),
        Errno::NOTDIR => because("folder_kind", ""),
        error => because("folder_unopened", &reason(error)),
    })?;
    match fstat(&folder) {
        Ok(found) if is_yours_alone(&found) => Ok(folder),
        _ => Err(because("folder_shared", "")),
    }
}

/// `strerror`.
fn reason(error: Errno) -> String {
    let said = io::Error::from(error).to_string();
    said.split(" (os error").next().unwrap_or_default().into()
}

/// The text of a file of the user's own that nobody else may write to, of at most `limit` bytes. `shared`
/// is what is said of one that is not theirs alone.
pub fn read(at: &OwnedFd, name: &str, limit: usize, shared: &str) -> Result<String, Unread> {
    let because = |what| {
        let limit = limit.to_string();
        Unread::Because(say("file", what, &[("limit", &limit)]))
    };
    let file = open_file(at, name).map_err(|error| match error {
        Errno::NOENT => Unread::Missing,
        Errno::LOOP => because("link"),
        _ => because("unreadable"),
    })?;
    let found = fstat(&file).map_err(|_| because("unreadable"))?;
    if !is_file(&found) {
        return Err(because("kind"));
    }
    if !is_yours_alone(&found) {
        return Err(Unread::Because(shared.to_owned()));
    }
    // It may have grown since.
    let read = at_most(file, limit).map_err(|_| because("unreadable"))?;
    let read = read.ok_or_else(|| because("large"))?;
    String::from_utf8(read).map_err(|_| because("text"))
}

/// What a file holds, or nothing when that is more than `limit` bytes.
pub fn at_most(file: OwnedFd, limit: usize) -> io::Result<Option<Vec<u8>>> {
    let mut read = Vec::new();
    let mut file = File::from(file).take(limit as u64 + 1);
    file.read_to_end(&mut read)?;
    Ok((read.len() <= limit).then_some(read))
}

/// The names in an open folder, in Python's order.
pub fn names(folder: &OwnedFd) -> Vec<Name> {
    let mut names: Vec<_> = entries(folder)
        .map(|(name, _)| Name::of(name.as_bytes()))
        .collect();
    names.sort();
    names
}

/// The first `most` names in an open folder that are no plain files, in Python's order, and whether there
/// are more. No others are kept meanwhile, however many somebody put there.
pub fn first_names(folder: &OwnedFd, most: usize) -> (Vec<Name>, bool) {
    let mut first = BTreeSet::new();
    let mut has_more = false;
    for (name, _) in entries(folder).filter(|(_, kind)| *kind != FileType::RegularFile) {
        first.insert(Name::of(name.as_bytes()));
        if first.len() > most {
            first.pop_last();
            has_more = true;
        }
    }
    (first.into_iter().collect(), has_more)
}

/// The names in an open folder that are `kind` and no link, and that `fits` takes, in order.
pub fn names_of(folder: &OwnedFd, kind: FileType, fits: fn(&str) -> bool) -> Vec<String> {
    let mut names: Vec<String> = entries(folder)
        .filter(|(_, found)| *found == kind)
        .filter_map(|(name, _)| name.into_string().ok().filter(|name| fits(name)))
        .collect();
    names.sort();
    names
}

/// What is in an open folder, each with what it is itself: a link is a link.
fn entries(folder: &OwnedFd) -> impl Iterator<Item = (OsString, FileType)> {
    let all = Dir::read_from(folder).into_iter().flatten().flatten();
    all.map(|one| {
        let name = OsStr::from_bytes(one.file_name().to_bytes()).to_owned();
        // Not every disk says it with the name.
        let kind = match one.file_type() {
            FileType::Unknown => kind_of(folder, &name),
            kind => kind,
        };
        (name, kind)
    })
    .filter(|(name, _)| name != "." && name != "..")
}

fn kind_of(folder: &OwnedFd, name: &OsStr) -> FileType {
    let found = statat(folder, name, AtFlags::SYMLINK_NOFOLLOW);
    found.map_or(FileType::Unknown, |found| {
        FileType::from_raw_mode(found.st_mode)
    })
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::fs;

    use super::*;

    #[test]
    fn the_first_names_are_kept_and_no_plain_file_is_one() {
        let place = tempfile::tempdir().unwrap();
        for name in ["d", "b", "e", "a", "c"] {
            fs::create_dir(place.path().join(name)).unwrap();
        }
        fs::write(place.path().join("README"), "").unwrap();
        let folder = open_folder(CWD, place.path()).unwrap();
        let first = |most| {
            let (names, has_more) = first_names(&folder, most);
            let names: Vec<String> = names.iter().map(Name::shown).collect();
            (names.concat(), has_more)
        };
        assert_eq!(first(2), ("ab".to_owned(), true));
        assert_eq!(first(4), ("abcd".to_owned(), true));
        assert_eq!(first(5), ("abcde".to_owned(), false));
    }
}
