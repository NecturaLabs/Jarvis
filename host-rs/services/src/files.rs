//! Writes the host's files: whole or not at all, and private where nobody else may read them.

use std::{
    fs::{self, File, Permissions},
    io::{self, Read as _, Write as _},
    os::unix::fs::{MetadataExt as _, PermissionsExt as _},
    path::Path,
};

use rustix::{
    fs::{CWD, Mode, OFlags, fchmod, fstat, openat},
    io::Errno,
    process::{geteuid, getuid},
};

/// The rights of a file that only its owner may read.
pub const PRIVATE: u32 = 0o600;
/// The rights of a file that everybody may read, such as a unit.
pub const OPEN: u32 = 0o644;

/// Writes `data` to `path` so that a reader sees the old file or the new one, never a part of
/// either. It goes through a new file with a name of its own in the same folder, so nothing that
/// was put at a name known before is written through.
pub fn write(path: &str, data: &[u8], mode: u32) -> io::Result<()> {
    let path = Path::new(path);
    let folder = path.parent().unwrap_or(Path::new("/"));
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    fs::create_dir_all(folder)?;
    let mut new = tempfile::Builder::new()
        .prefix(&format!(".{name}."))
        .suffix(".tmp")
        .tempfile_in(folder)?;
    let file = new.as_file_mut();
    file.set_permissions(Permissions::from_mode(mode))?;
    file.write_all(data)?;
    file.sync_all()?;
    new.persist(path)?;
    Ok(())
}

/// Writes `text` to `path` unless it is there already.
///
/// A restart also restarts the model server when a file of it is newer than the server, so a file
/// that says the same keeps its time. One that is open to more than `mode` is narrowed, which does
/// not change its time.
pub fn write_if_changed(path: &str, text: &str, mode: u32) -> io::Result<()> {
    if !fs::read_to_string(path).is_ok_and(|now| now == text) {
        return write(path, text.as_bytes(), mode);
    }
    let now = fs::metadata(path)?.permissions().mode() & 0o7777;
    if now & !mode != 0 {
        fs::set_permissions(path, Permissions::from_mode(now & mode))?;
    }
    Ok(())
}

/// Makes a folder that only the user may enter, with those above it, and takes the rights of others
/// away from one that is there. Somebody else's stays as it is.
pub fn private_folder(folder: &Path) -> io::Result<()> {
    jarvis_system::folder::make(folder)?;
    let found = fs::metadata(folder)?;
    if found.uid() == geteuid().as_raw() && found.mode() & 0o077 != 0 {
        fs::set_permissions(folder, Permissions::from_mode(0o700))?;
    }
    Ok(())
}

/// Writes a file that only the user can read, in folders that only the user can enter.
pub fn write_private(path: &str, text: &str) -> io::Result<()> {
    if let Some(folder) = Path::new(path).parent() {
        jarvis_system::folder::make(folder)?;
    }
    write(path, text.as_bytes(), PRIVATE)
}

/// Reads a file that only the user can read. `None` when there is none.
///
/// What is checked is what is read: the file is opened once. A link, somebody else's file and one
/// that others can read are errors.
pub fn read_private(path: &str) -> io::Result<Option<String>> {
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
    let mut file: File = match openat(CWD, path, flags, Mode::empty()) {
        Ok(file) => file.into(),
        Err(Errno::NOENT) => return Ok(None),
        Err(error) => return Err(error.into()),
    };
    let found = file.metadata()?;
    let own = found.is_file() && found.uid() == getuid().as_raw();
    if !own || found.mode() & 0o077 != 0 {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    let mut text = String::new();
    file.read_to_string(&mut text)?;
    Ok(Some(text))
}

/// Opens the file of a lock that Python takes, too, and makes it if there is none.
pub fn lock_file(path: &str) -> io::Result<File> {
    let flags = OFlags::RDWR | OFlags::CREATE | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let file = openat(CWD, path, flags, Mode::from_raw_mode(PRIVATE))?;
    Ok(file.into())
}

/// Makes sure that there is a file at `path` which only the user can read, for a program that
/// writes there later. A link is an error and never followed.
pub fn private_file(path: &str) -> io::Result<()> {
    let flags = OFlags::RDONLY | OFlags::CREATE | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let private = Mode::from_raw_mode(PRIVATE);
    let file = openat(CWD, path, flags, private)?;
    let found = fstat(&file)?;
    if found.st_uid == geteuid().as_raw() && found.st_mode & 0o077 != 0 {
        fchmod(&file, private)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::{
        os::unix::fs::symlink,
        time::{Duration, SystemTime},
    };

    use super::*;

    fn rights(path: impl AsRef<Path>) -> u32 {
        fs::metadata(path).unwrap().mode() & 0o7777
    }

    #[test]
    fn a_file_is_replaced_whole_and_nothing_stays_beside_it() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("made/a.service");
        let path = path.to_str().unwrap();
        for text in ["one, longer", "two"] {
            write(path, text.as_bytes(), OPEN).unwrap();
            assert_eq!(fs::read_to_string(path).unwrap(), text);
        }
        assert_eq!(rights(path), OPEN);
        let folder = fs::read_dir(home.path().join("made")).unwrap();
        assert_eq!(folder.count(), 1);
    }

    #[test]
    fn a_file_that_cannot_be_written_stays_as_it_was() {
        let home = tempfile::tempdir().unwrap();
        // A folder cannot be replaced by a file.
        let path = home.path().join("taken");
        fs::create_dir_all(path.join("in")).unwrap();
        assert!(write(path.to_str().unwrap(), b"new", OPEN).is_err());
        assert_eq!(fs::read_dir(home.path()).unwrap().count(), 1);
    }

    #[test]
    fn the_same_text_keeps_its_time_and_loses_only_rights() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("profile.json");
        let name = path.to_str().unwrap();
        fs::write(&path, "same").unwrap();
        fs::set_permissions(&path, Permissions::from_mode(0o644)).unwrap();
        let old = SystemTime::now() - Duration::from_secs(3600);
        fs::File::open(&path).unwrap().set_modified(old).unwrap();

        write_if_changed(name, "same", PRIVATE).unwrap();
        assert_eq!(fs::metadata(&path).unwrap().modified().unwrap(), old);
        assert_eq!(rights(&path), PRIVATE);
        // One that is narrower already is not opened up.
        write_if_changed(name, "same", OPEN).unwrap();
        assert_eq!(rights(&path), PRIVATE);

        write_if_changed(name, "other", OPEN).unwrap();
        assert_ne!(fs::metadata(&path).unwrap().modified().unwrap(), old);
    }

    #[test]
    fn a_private_file_is_made_or_narrowed_and_never_through_a_link() {
        let home = tempfile::tempdir().unwrap();
        let at = |name: &str| home.path().join(name).to_str().unwrap().to_owned();
        private_file(&at("new")).unwrap();
        assert_eq!(rights(at("new")), PRIVATE);

        fs::write(at("old"), "kept").unwrap();
        fs::set_permissions(at("old"), Permissions::from_mode(0o644)).unwrap();
        symlink(at("old"), at("link")).unwrap();
        assert!(private_file(&at("link")).is_err());
        assert_eq!(rights(at("old")), 0o644);
        private_file(&at("old")).unwrap();
        assert_eq!(rights(at("old")), PRIVATE);
        assert_eq!(fs::read_to_string(at("old")).unwrap(), "kept");
    }

    #[test]
    fn only_a_private_file_of_the_users_own_is_read() {
        let home = tempfile::tempdir().unwrap();
        let at = |name: &str| home.path().join(name).to_str().unwrap().to_owned();
        assert_eq!(read_private(&at("none")).unwrap(), None);

        write_private(&at("a/key"), "secret").unwrap();
        assert_eq!(rights(at("a")), 0o700);
        assert_eq!(rights(at("a/key")), PRIVATE);
        assert_eq!(read_private(&at("a/key")).unwrap().unwrap(), "secret");

        symlink(at("a/key"), at("link")).unwrap();
        fs::set_permissions(at("a/key"), Permissions::from_mode(0o640)).unwrap();
        for name in ["link", "a", "a/key"] {
            assert!(read_private(&at(name)).is_err(), "{name}");
        }
    }

    #[test]
    fn a_private_folder_is_private_with_those_made_above_it() {
        let home = tempfile::tempdir().unwrap();
        private_folder(&home.path().join("a/b")).unwrap();
        assert_eq!(rights(home.path().join("a")), 0o700);
        let open = home.path().join("open");
        fs::create_dir(&open).unwrap();
        fs::set_permissions(&open, Permissions::from_mode(0o755)).unwrap();
        private_folder(&open).unwrap();
        assert_eq!(rights(&open), 0o700);
    }
}
