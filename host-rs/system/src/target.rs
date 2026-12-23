//! Writes and deletes a file by its name in a folder that is open.
//!
//! No link is followed. What is there must still be what the caller looked at, and a new file takes its
//! place at once, so there is never half of one. A caller stops waiting after a while, so what is done
//! has a time after which nothing is changed. It is looked at right before each change.

use std::{
    ffi::{OsStr, OsString},
    fs::{self, File},
    io::{self, Write as _},
    os::{
        fd::{AsFd, OwnedFd},
        unix::fs::{MetadataExt as _, PermissionsExt as _},
    },
};

use rustix::{
    fs::{
        AtFlags, FileType, Mode, OFlags, RenameFlags, Stat, linkat, mkdirat, openat, renameat,
        renameat_with, statat, unlinkat,
    },
    io::Errno,
};

use crate::{
    alone::{Alone, WAIT, alone},
    until::Until,
};

const FOLDER: Mode = Mode::from_raw_mode(0o755);
/// What a file that replaces another keeps of its rights: never one to run it.
const CARRIED: u32 = 0o666;

/// Tells a file from another of the same size, and from itself written again: its number, and when it
/// and its details last changed, in nanoseconds. Nobody can set the last one back.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct State {
    pub size: i64,
    pub identity: [i64; 3],
}

impl State {
    /// Each time is given in seconds and the nanoseconds after them.
    #[expect(clippy::cast_possible_wrap, reason = "Python reads the same bits")]
    fn new(size: i64, number: u64, changed: (i64, i64), touched: (i64, i64)) -> Self {
        let time = |(seconds, rest): (i64, i64)| seconds * 1_000_000_000 + rest;
        Self {
            size,
            identity: [number as i64, time(changed), time(touched)],
        }
    }
}

impl From<&fs::Metadata> for State {
    #[expect(clippy::cast_possible_wrap, reason = "no file is that long")]
    fn from(found: &fs::Metadata) -> Self {
        Self::new(
            found.len() as i64,
            found.ino(),
            (found.mtime(), found.mtime_nsec()),
            (found.ctime(), found.ctime_nsec()),
        )
    }
}

impl From<&Stat> for State {
    #[expect(clippy::cast_possible_wrap, reason = "nanoseconds are below a billion")]
    fn from(found: &Stat) -> Self {
        Self::new(
            found.st_size,
            found.st_ino,
            (found.st_mtime, found.st_mtime_nsec as i64),
            (found.st_ctime, found.st_ctime_nsec as i64),
        )
    }
}

/// Why nothing was done.
#[derive(Debug)]
pub enum No {
    /// What is there is not what was looked at.
    Changed,
    /// It has a second name on disk.
    Linked,
    Late,
    System(io::Error),
}

impl From<io::Error> for No {
    fn from(error: io::Error) -> Self {
        Self::System(error)
    }
}

impl From<Errno> for No {
    fn from(error: Errno) -> Self {
        Self::System(error.into())
    }
}

/// What a name in an open folder is itself, even if it is a link.
pub fn itself(folder: impl AsFd, name: &OsStr) -> Result<Stat, Errno> {
    statat(folder, name, AtFlags::SYMLINK_NOFOLLOW)
}

pub fn kind(found: &Stat) -> FileType {
    FileType::from_raw_mode(found.st_mode)
}

/// Opens a folder inside an open one, and never through a link. A missing one is made when that may
/// still be done by the time in `make`.
pub fn enter(folder: impl AsFd, name: &OsStr, make: Option<Until>) -> Result<OwnedFd, No> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    match (openat(&folder, name, flags, Mode::empty()), make) {
        (Err(Errno::NOENT), Some(until)) => {
            if until.is_over() {
                return Err(No::Late);
            }
            match mkdirat(&folder, name, FOLDER) {
                Err(error) if error != Errno::EXIST => return Err(error.into()),
                _ => {} // it is there now, whoever made it
            }
            Ok(openat(&folder, name, flags, Mode::empty())?)
        }
        (opened, _) => Ok(opened?),
    }
}

/// A file by its name in its open folder.
pub struct Target<'a> {
    pub folder: OwnedFd,
    pub name: &'a OsStr,
    /// A second name on disk is refused.
    pub single: bool,
    /// The file that was looked at, or none when nothing was there.
    pub old: Option<State>,
    /// The rights of a file that replaces none.
    pub rights: Mode,
    pub until: Until,
}

impl Target<'_> {
    /// Keeps others out of the folder, from the last look at the file until it is changed.
    pub fn alone(&self) -> Result<Alone, No> {
        alone(&self.folder, self.until.left().min(WAIT)).ok_or(No::Late)
    }

    /// Puts a new file in place of the one that was looked at. `written` comes just before that, once
    /// the new one is on the disk.
    pub fn replace(
        &self,
        content: &[u8],
        written: impl FnOnce() -> io::Result<()>,
    ) -> Result<(), No> {
        let rights = self.old_rights()?;
        self.in_time()?;
        let (new, mut file) = self.beside(rights.is_some())?;
        let filled = (|| -> Result<(), No> {
            if let Some(rights) = rights {
                file.set_permissions(fs::Permissions::from_mode(rights))?;
            }
            file.write_all(content)?;
            file.sync_all()?;
            let _alone = self.alone()?;
            written()?;
            self.old_rights()?;
            self.in_time()?;
            if self.old.is_some() {
                return Ok(renameat(&self.folder, &*new, &self.folder, self.name)?);
            }
            // Nothing was there. What came since stays.
            self.name_new(&new).map_err(|error| match error {
                Errno::EXIST => No::Changed,
                error => error.into(),
            })
        })();
        self.left(&new, filled)
    }

    /// Makes a file that is not there yet. It gets its name once it is whole.
    pub fn create(&self, content: &[u8]) -> Result<(), No> {
        self.in_time()?;
        let (new, mut file) = self.beside(false)?;
        let filled = (|| {
            file.write_all(content)?;
            self.in_time()?;
            Ok(self.name_new(&new)?)
        })();
        self.left(&new, filled)
    }

    /// Leaves nothing of a file that did not get its name.
    fn left(&self, new: &OsStr, filled: Result<(), No>) -> Result<(), No> {
        if filled.is_err() {
            let _ = unlinkat(&self.folder, new, AtFlags::empty());
        }
        filled
    }

    /// Gives a new file its name, unless something has it.
    fn name_new(&self, new: &OsStr) -> Result<(), Errno> {
        let folder = &self.folder;
        match renameat_with(folder, new, folder, self.name, RenameFlags::NOREPLACE) {
            // Some drives of other systems and of the network cannot do that at once.
            Err(Errno::INVAL | Errno::NOSYS) => {
                linkat(folder, new, folder, self.name, AtFlags::empty())?;
                unlinkat(folder, new, AtFlags::empty())
            }
            named => named,
        }
    }

    /// Deletes the file that was looked at.
    pub fn delete(&self) -> Result<(), No> {
        let _alone = self.alone()?;
        if self.old_rights()?.is_none() {
            return Err(No::Changed);
        }
        self.in_time()?;
        Ok(unlinkat(&self.folder, self.name, AtFlags::empty())?)
    }

    /// A new file next to the one to write. Nobody else can read it while it has not got the rights of
    /// the one that it replaces.
    pub fn beside(&self, replaces: bool) -> Result<(OsString, File), No> {
        let chance = getrandom::u64().map_err(io::Error::other)?;
        let name = OsString::from(format!(".{:012x}.tmp", chance & 0xffff_ffff_ffff));
        let flags = OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW;
        let rights = if replaces {
            Mode::from_raw_mode(0o600)
        } else {
            self.rights
        };
        let file = openat(&self.folder, &*name, flags | OFlags::CLOEXEC, rights)?;
        Ok((name, file.into()))
    }

    /// The rights that the file has, if it is there. It must be the one that was looked at.
    fn old_rights(&self) -> Result<Option<u32>, No> {
        let found = match itself(&self.folder, self.name) {
            Err(Errno::NOENT) => None,
            found => Some(found?),
        };
        let is_other = |found: &Stat| kind(found) != FileType::RegularFile;
        if found.as_ref().is_some_and(is_other) || found.as_ref().map(State::from) != self.old {
            return Err(No::Changed);
        }
        if self.single && found.as_ref().is_some_and(|found| found.st_nlink > 1) {
            return Err(No::Linked);
        }
        Ok(found.map(|found| found.st_mode & CARRIED))
    }

    pub fn in_time(&self) -> Result<(), No> {
        if self.until.is_over() {
            return Err(No::Late);
        }
        Ok(())
    }
}
