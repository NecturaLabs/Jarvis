//! Opens a file whose path was checked before, so that nothing put in its place since is read.

use std::{
    ffi::OsStr,
    fs::File,
    io::Read as _,
    os::{
        fd::{AsFd, OwnedFd},
        unix::fs::MetadataExt as _,
    },
    path::Path,
};

use rustix::{
    fs::{CWD, Mode, OFlags, ResolveFlags, openat, openat2},
    io::Errno,
};

/// Why a file was not opened.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Refusal {
    Missing,
    Folder,
    /// A folder on the way is a link, or no folder, since the path was checked.
    Swapped,
    Unopened,
    NotRegular,
    /// It has a second name on disk, which may stand for a file that must not be read.
    Linked,
}

impl Refusal {
    /// Its name in `contracts/files.json`.
    pub fn name(self) -> &'static str {
        match self {
            Self::Missing => "missing",
            Self::Folder => "folder",
            Self::Swapped => "swapped",
            Self::Unopened => "unopened",
            Self::NotRegular => "not_regular",
            Self::Linked => "linked",
        }
    }
}

/// Opens the folder at `path`, an absolute one, to read what is in it. It follows no link on the way.
pub fn open_folder(path: &Path) -> Result<OwnedFd, Errno> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC;
    openat2(CWD, path, flags, Mode::empty(), ResolveFlags::NO_SYMLINKS)
}

/// Whether a folder was not opened because a name on the way became a link or a file.
pub fn is_swapped(error: Errno) -> bool {
    matches!(error, Errno::LOOP | Errno::NOTDIR)
}

/// Opens the file at `path`, an absolute one, for reading. It follows no link on the way and never
/// waits for a pipe. The folder it is in must be one that may be listed, as in Python. With `single`, a file with a second name on disk is refused.
pub fn open_regular(path: &Path, single: bool) -> Result<File, Refusal> {
    let (Some(name), Some(within)) = (path.file_name(), path.parent()) else {
        return Err(Refusal::Folder);
    };
    let folder = open_folder(within).map_err(|error| match error {
        Errno::NOENT => Refusal::Missing,
        error if is_swapped(error) => Refusal::Swapped,
        _ => Refusal::Unopened,
    })?;
    open_regular_in(folder, name, single)
}

/// The same for a name in an open folder.
pub fn open_regular_in(folder: impl AsFd, name: &OsStr, single: bool) -> Result<File, Refusal> {
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
    let file = openat(folder, name, flags, Mode::empty());
    let file = File::from(file.map_err(|error| match error {
        Errno::NOENT => Refusal::Missing,
        _ => Refusal::Unopened,
    })?);
    let found = file.metadata().map_err(|_| Refusal::Unopened)?;
    if found.is_dir() {
        return Err(Refusal::Folder);
    }
    if !found.is_file() {
        return Err(Refusal::NotRegular);
    }
    if single && found.nlink() > 1 {
        return Err(Refusal::Linked);
    }
    Ok(file)
}

/// Reads a file that a program wrote which may have been made to do harm: none that is a link, not
/// a regular file or larger than `limit`.
pub fn read_written(path: &Path, limit: u64) -> Option<Vec<u8>> {
    let file = written(path)?;
    if file.metadata().ok()?.len() > limit {
        return None;
    }
    let mut read = Vec::new();
    file.take(limit).read_to_end(&mut read).ok()?;
    Some(read)
}

/// Opens such a file, unless it is a link or no regular file.
pub fn written(path: &Path) -> Option<File> {
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
    let file = File::from(openat(CWD, path, flags, Mode::empty()).ok()?);
    file.metadata()
        .is_ok_and(|found| found.is_file())
        .then_some(file)
}
