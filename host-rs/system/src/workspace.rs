//! Whether Jarvis's own folder is safe to write in: the user's alone, so that nobody else can put
//! another in its place. One that is missing is made. One that is there is never changed to fit.

use std::{
    fs::{self, DirBuilder, Metadata},
    io,
    os::unix::fs::{DirBuilderExt as _, MetadataExt as _},
    path::{Path, PathBuf},
};

use rustix::process::geteuid;

const OTHERS_WRITE: u32 = 0o022;
/// On a folder where only the owner of a file may rename it.
const STICKY: u32 = 0o1000;

/// Why the folder cannot be used.
#[derive(Debug)]
pub enum Fault {
    Unread(io::Error),
    Unmade(io::Error),
    Link,
    NotFolder,
    OtherOwner,
    OthersWrite,
    /// This folder further up is another user's.
    AboveOwner(PathBuf),
    /// Others may write to this folder further up.
    AboveWrite(PathBuf),
}

impl Fault {
    /// The name of its words in `contracts/files.json`, under `workspace`.
    pub fn name(&self) -> &'static str {
        match self {
            Self::Unread(_) => "unread_why",
            Self::Unmade(_) => "unmade",
            Self::Link => "link",
            Self::NotFolder => "not_folder",
            Self::OtherOwner => "other_owner",
            Self::OthersWrite => "others_write",
            Self::AboveOwner(_) => "above_owner",
            Self::AboveWrite(_) => "above_write",
        }
    }
}

/// What is wrong with the folder that the user named, or nothing when it can be used. A link at its
/// own name is refused, one further up is not: `real` follows those. With `create` a missing one is
/// made.
pub fn fault(folder: &Path, create: bool, real: impl Fn(&Path) -> PathBuf) -> Option<Fault> {
    let above = || of_those_above(&real(folder));
    match fs::symlink_metadata(folder) {
        Ok(found) => of_folder(&found).or_else(above),
        Err(error) if error.kind() != io::ErrorKind::NotFound => Some(Fault::Unread(error)),
        Err(_) if create => match make(folder) {
            Ok(found) => of_folder(&found).or_else(above),
            Err(error) => Some(Fault::Unmade(error)),
        },
        Err(_) => above(),
    }
}

fn make(folder: &Path) -> io::Result<Metadata> {
    if let Some(above) = folder.parent() {
        fs::create_dir_all(above)?;
    }
    match DirBuilder::new().mode(0o700).create(folder) {
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
        made => made?,
    }
    fs::symlink_metadata(folder)
}

/// Why a folder is not the user's alone.
pub fn of_folder(found: &Metadata) -> Option<Fault> {
    if found.is_symlink() {
        Some(Fault::Link)
    } else if !found.is_dir() {
        Some(Fault::NotFolder)
    } else if found.uid() != geteuid().as_raw() {
        Some(Fault::OtherOwner)
    } else if found.mode() & OTHERS_WRITE != 0 {
        Some(Fault::OthersWrite)
    } else {
        None
    }
}

/// Why a folder further up lets someone else move this one away.
fn of_those_above(real: &Path) -> Option<Fault> {
    real.ancestors().skip(1).find_map(|folder| {
        let found = fs::symlink_metadata(folder).ok()?;
        if found.uid() != 0 && found.uid() != geteuid().as_raw() {
            Some(Fault::AboveOwner(folder.to_owned()))
        } else if found.mode() & OTHERS_WRITE != 0 && found.mode() & STICKY == 0 {
            Some(Fault::AboveWrite(folder.to_owned()))
        } else {
            None
        }
    })
}
