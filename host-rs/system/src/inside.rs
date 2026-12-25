//! Work in the folders of a profile that a worker in its sandbox can write.
//!
//! As `webchat/profilefiles.py`: a worker that was taken over could leave a link in place of a file
//! or folder, to have this program change another account's files. So a folder is opened without
//! following one on the way, and what is done in it is done by the open folder, which stays the
//! same one whatever is put at its name.

use std::{
    fs::{DirBuilder, File},
    io,
    os::{
        fd::{AsRawFd as _, OwnedFd},
        unix::fs::DirBuilderExt as _,
    },
    path::{Path, PathBuf},
    time::{Duration, Instant},
};

use crate::alone::{Alone, WAIT, alone, hold};
use rustix::{
    fs::{
        AtFlags, Dir, FileType, Mode, OFlags, ResolveFlags, Stat, fchmod, linkat, mkdirat, open,
        openat2, renameat, statat, unlinkat,
    },
    io::Errno,
    path::Arg,
};

const FOLDER: OFlags = OFlags::RDONLY
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);
/// `openat2` refuses a mode with the bits that say what kind of file it is.
const ANY_MODE: Mode = Mode::from_bits_retain(0o7777);
const NO_LINK: ResolveFlags = ResolveFlags::NO_SYMLINKS.union(ResolveFlags::BENEATH);

/// The folder of an account's state, made when it is missing. No link leads to it, and a worker cannot
/// put one in its place (`SHOWN` in `webchat/profilefiles.py`): so its files may be named by their path.
pub fn state_folder(profile: &Path) -> io::Result<PathBuf> {
    made(profile, ["state", "jarvis"])?;
    Ok(profile.join("state/jarvis"))
}

/// A folder of an account, each `step` in the one before, made with those above it when it is missing.
pub fn made<const N: usize>(profile: &Path, steps: [&str; N]) -> io::Result<Inside> {
    DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(profile)?;
    let root = Inside::root(profile)?;
    steps
        .iter()
        .try_fold(root, |folder, step| folder.folder(step))
}

/// An open folder of an account.
pub struct Inside(OwnedFd);

impl Inside {
    /// Opens the folder that a worker cannot replace: the profile itself, or its workspace.
    pub fn root(folder: &Path) -> io::Result<Self> {
        Ok(Self(open(folder, FOLDER, Mode::empty())?))
    }

    /// An error when `folder` is not there, or a part of it is a link.
    pub fn open(profile: &Path, folder: &str) -> io::Result<Self> {
        Self::root(profile)?.step(folder)
    }

    /// Lets nobody but the user look into it, whatever it was before.
    pub fn close_to_others(&self) -> io::Result<()> {
        Ok(fchmod(&self.0, Mode::RWXU)?)
    }

    /// The folder `name` in this one.
    pub fn step(&self, name: impl Arg) -> io::Result<Self> {
        let opened = openat2(&self.0, name, FOLDER, Mode::empty(), NO_LINK)?;
        Ok(Self(opened))
    }

    /// A handle on the folder `name` that also one gives which may not be looked into.
    pub fn handle(&self, name: &str) -> io::Result<OwnedFd> {
        let flags = OFlags::PATH | FOLDER;
        Ok(openat2(&self.0, name, flags, Mode::empty(), NO_LINK)?)
    }

    /// Where this folder is now, whatever stands at the name it was opened by.
    pub fn place(&self) -> io::Result<PathBuf> {
        std::fs::read_link(format!("/proc/self/fd/{}", self.0.as_raw_fd()))
    }

    pub fn into_handle(self) -> OwnedFd {
        self.0
    }

    /// The folder `name` in this one, made when it is missing.
    pub fn folder(&self, name: &str) -> io::Result<Self> {
        match mkdirat(&self.0, name, Mode::RWXU) {
            Err(error) if error != Errno::EXIST => Err(error.into()),
            _ => self.step(name),
        }
    }

    /// Opens a file, never through a link and never waiting for the other end of a pipe.
    pub fn file(&self, name: &str, flags: OFlags) -> io::Result<File> {
        self.file_with(name, flags, Mode::empty())
    }

    pub fn file_with(&self, name: &str, flags: OFlags, mode: Mode) -> io::Result<File> {
        let flags = flags | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
        Ok(openat2(&self.0, name, flags, mode & ANY_MODE, NO_LINK)?.into())
    }

    /// The names in this folder, in the order the disk has them.
    pub fn names(&self) -> io::Result<impl Iterator<Item = rustix::io::Result<Vec<u8>>> + use<>> {
        let names =
            Dir::read_from(&self.0)?.map(|entry| Ok(entry?.file_name().to_bytes().to_vec()));
        Ok(names.filter(|name| !matches!(name.as_deref(), Ok(b"." | b".."))))
    }

    /// What is at `name`, a link itself and not what it leads to.
    pub fn info(&self, name: impl Arg) -> io::Result<Stat> {
        Ok(statat(&self.0, name, AtFlags::SYMLINK_NOFOLLOW)?)
    }

    /// Keeps others out of this folder, from the last look at a file until it is changed.
    pub fn alone(&self) -> io::Result<Alone> {
        alone(&self.0, WAIT).ok_or_else(|| io::ErrorKind::TimedOut.into())
    }

    /// The same until this folder is closed. It returns what is left of the wait, for whoever holds
    /// several.
    pub fn hold(&self, wait: Duration) -> io::Result<Duration> {
        let start = Instant::now();
        if hold(&self.0, wait) {
            return Ok(wait.saturating_sub(start.elapsed()));
        }
        Err(io::ErrorKind::TimedOut.into())
    }

    fn at(&self, name: &str) -> Option<FileType> {
        let found = self.info(name).ok()?;
        Some(FileType::from_raw_mode(found.st_mode))
    }

    pub fn has(&self, name: &str) -> bool {
        self.at(name).is_some()
    }

    pub fn has_file(&self, name: &str) -> bool {
        self.at(name) == Some(FileType::RegularFile)
    }

    pub fn has_link(&self, name: &str) -> bool {
        self.at(name) == Some(FileType::Symlink)
    }

    pub fn remove(&self, name: impl Arg) -> io::Result<()> {
        self.remove_with(name, AtFlags::empty())
    }

    pub fn remove_with(&self, name: impl Arg, flags: AtFlags) -> io::Result<()> {
        Ok(unlinkat(&self.0, name, flags)?)
    }

    /// Moves a file to another folder, in place of what has its name there.
    pub fn give(&self, name: &str, to: &Self) -> io::Result<()> {
        Ok(renameat(&self.0, name, &to.0, name)?)
    }

    /// Moves what is at `name`, a folder too, to another folder and under a name of its own there.
    pub fn give_as(&self, name: impl Arg, to: &Self, new: &str) -> io::Result<()> {
        Ok(renameat(&self.0, name, &to.0, new)?)
    }

    /// Gives a file another name here, in place of what has it.
    pub fn rename(&self, name: &str, new: &str) -> io::Result<()> {
        Ok(renameat(&self.0, name, &self.0, new)?)
    }

    /// Gives a file a second name, an error where there is one already.
    pub fn link(&self, name: &str, new: &str) -> io::Result<()> {
        self.link_to(name, self, new)
    }

    /// Gives a file a second name in another folder of the disk, an error where there is one already.
    pub fn link_to(&self, name: &str, to: &Self, new: &str) -> io::Result<()> {
        Ok(linkat(&self.0, name, &to.0, new, AtFlags::empty())?)
    }
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::symlink};

    use super::*;
    use crate::folder::Private;

    #[test]
    fn no_link_is_followed_and_a_folder_stays_the_one_that_was_opened() {
        let root = Private::new(&std::env::temp_dir(), "jarvis-inside-").unwrap();
        let (mine, theirs) = (root.path().join("mine"), root.path().join("theirs"));
        for profile in [&mine, &theirs] {
            fs::create_dir_all(profile.join("state/logs")).unwrap();
            fs::write(profile.join("state/logs/kept"), "words").unwrap();
        }
        let logs = Inside::open(&mine, "state/logs").unwrap();
        // The folder is replaced after it was opened.
        fs::rename(mine.join("state"), mine.join("moved")).unwrap();
        symlink(theirs.join("state"), mine.join("state")).unwrap();
        logs.give("kept", &logs.folder("aside").unwrap()).unwrap();
        assert!(mine.join("moved/logs/aside/kept").is_file());
        assert!(theirs.join("state/logs/kept").is_file());
        for refused in ["state", "state/logs", "state/none", "../theirs", "none"] {
            assert!(Inside::open(&mine, refused).is_err(), "{refused}");
        }
        symlink(
            theirs.join("state/logs/kept"),
            mine.join("moved/logs/linked"),
        )
        .unwrap();
        symlink(theirs.join("state"), mine.join("moved/logs/folder")).unwrap();
        assert!(logs.has("linked") && logs.has_link("linked") && !logs.has_file("linked"));
        assert!(!logs.has("kept"));
        assert!(logs.folder("folder").is_err());
        logs.remove("linked").unwrap();
        assert!(!logs.has("linked") && theirs.join("state/logs/kept").is_file());
    }
}
