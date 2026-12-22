//! Private folders for one piece of work, removed with it.

use std::{
    ffi::OsStr,
    fs::{self, DirBuilder},
    io,
    os::unix::{ffi::OsStrExt as _, fs::DirBuilderExt as _},
    path::{Path, PathBuf},
    time::{Duration, SystemTime},
};

/// Makes a folder that only the user may enter, and those on the way to it.
pub fn make(folder: &Path) -> io::Result<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(folder)
}

/// A new folder with a name of its own. It goes, with all in it, when this is dropped.
#[derive(Debug)]
pub struct Private(PathBuf);

impl Private {
    /// Makes it in `within`, with a name that starts with `prefix`.
    pub fn new(within: &Path, prefix: &str) -> io::Result<Self> {
        loop {
            let chance = getrandom::u64().map_err(io::Error::other)?;
            let path = within.join(format!("{prefix}{chance:016x}"));
            match DirBuilder::new().mode(0o700).create(&path) {
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
                made => return made.map(|()| Self(path)),
            }
        }
    }

    pub fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for Private {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Removes the private folders in `within` that a program left which ended before its work did.
pub fn sweep(within: &Path, prefix: &str, older: Duration) {
    let Ok(all) = fs::read_dir(within) else {
        return;
    };
    let now = SystemTime::now();
    for left in all.flatten() {
        let ours = OsStr::as_bytes(&left.file_name()).starts_with(prefix.as_bytes());
        // Neither follows a link.
        let folder = ours
            .then(|| left.metadata().ok())
            .flatten()
            .filter(fs::Metadata::is_dir);
        let since = folder.and_then(|folder| now.duration_since(folder.modified().ok()?).ok());
        if since.is_some_and(|since| since > older) {
            let _ = fs::remove_dir_all(left.path());
        }
    }
}
