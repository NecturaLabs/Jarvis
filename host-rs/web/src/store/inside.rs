//! Work in the folders of a profile that a worker in its sandbox can write.
//!
//! As `webchat/profilefiles.py`: a worker that was taken over could leave a link in place of a file
//! or folder, to have this program change another account's files. So a folder is opened without
//! following one on the way, and what is done in it is done by the open folder, which stays the
//! same one whatever is put at its name.

use std::{io, os::fd::OwnedFd, path::Path};

use rustix::fs::{
    AtFlags, FileType, Mode, OFlags, ResolveFlags, Stat, mkdirat, open, openat2, renameat, statat,
    unlinkat,
};

const FOLDER: OFlags = OFlags::RDONLY
    .union(OFlags::DIRECTORY)
    .union(OFlags::NOFOLLOW)
    .union(OFlags::CLOEXEC);
const NO_LINK: ResolveFlags = ResolveFlags::NO_SYMLINKS.union(ResolveFlags::BENEATH);

/// An open folder of a profile.
pub struct Inside(OwnedFd);

impl Inside {
    /// An error when `folder` is not there, or a part of it is a link.
    pub fn open(profile: &Path, folder: &str) -> io::Result<Self> {
        // The profile itself is no worker's to replace.
        let profile = open(profile, FOLDER, Mode::empty())?;
        Ok(Self(openat2(
            &profile,
            folder,
            FOLDER,
            Mode::empty(),
            NO_LINK,
        )?))
    }

    /// The folder `name` in this one, made when it is missing.
    pub fn folder(&self, name: &str) -> io::Result<Self> {
        match mkdirat(&self.0, name, Mode::RWXU) {
            Err(error) if error != rustix::io::Errno::EXIST => return Err(error.into()),
            _ => {}
        }
        Ok(Self(openat2(
            &self.0,
            name,
            FOLDER,
            Mode::empty(),
            NO_LINK,
        )?))
    }

    /// What is at `name`, a link itself and not what it leads to.
    fn at(&self, name: &str) -> Option<FileType> {
        let found: Stat = statat(&self.0, name, AtFlags::SYMLINK_NOFOLLOW).ok()?;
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

    pub fn remove(&self, name: &str) -> io::Result<()> {
        Ok(unlinkat(&self.0, name, AtFlags::empty())?)
    }

    /// Moves a file to another folder, in place of what has its name there.
    pub fn give(&self, name: &str, to: &Self) -> io::Result<()> {
        Ok(renameat(&self.0, name, &to.0, name)?)
    }
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::symlink};

    use super::*;
    use crate::store::token;

    #[test]
    fn no_link_is_followed_and_a_folder_stays_the_one_that_was_opened() {
        let root = std::env::temp_dir().join(format!("jarvis-web-{}", token().unwrap()));
        let (mine, theirs) = (root.join("mine"), root.join("theirs"));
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
        fs::remove_dir_all(root).unwrap();
    }
}
