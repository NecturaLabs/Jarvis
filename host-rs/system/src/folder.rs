//! Private folders for one piece of work, removed with it.

use std::{
    ffi::OsStr,
    fs::{self, DirBuilder, Permissions},
    io,
    os::unix::{
        ffi::OsStrExt as _,
        fs::{DirBuilderExt as _, PermissionsExt as _},
    },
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
        remove(&self.0);
    }
}

/// Removes a folder and all in it, also what a program made to be in the way: folders that nobody may
/// look into. What cannot be removed stays, and the rest goes all the same.
fn remove(folder: &Path) {
    if fs::remove_dir_all(folder).is_ok() {
        return;
    }
    let _ = fs::set_permissions(folder, Permissions::from_mode(0o700));
    for left in fs::read_dir(folder).into_iter().flatten().flatten() {
        // Neither follows a link.
        if left.file_type().is_ok_and(|kind| kind.is_dir()) {
            remove(&left.path());
        } else {
            let _ = fs::remove_file(left.path());
        }
    }
    let _ = fs::remove_dir(folder);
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
            remove(&left.path());
        }
    }
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use super::*;

    #[test]
    fn a_folder_goes_with_what_a_program_locked_in_it() {
        let place = Private::new(&std::env::temp_dir(), "jarvis-system-").unwrap();
        let work = Private::new(place.path(), "work-").unwrap();
        let kept = place.path().join("kept");
        fs::write(&kept, "mine").unwrap();
        let locked = work.path().join("a/b");
        fs::create_dir_all(&locked).unwrap();
        fs::write(locked.join("file"), "").unwrap();
        std::os::unix::fs::symlink(place.path(), work.path().join("a/out")).unwrap();
        for folder in [&locked, &work.path().join("a")] {
            fs::set_permissions(folder, Permissions::from_mode(0o000)).unwrap();
        }
        let path = work.path().to_owned();
        drop(work);
        assert!(!path.exists());
        assert_eq!(fs::read_to_string(kept).unwrap(), "mine");
    }
}
