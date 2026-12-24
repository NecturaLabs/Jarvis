//! Opens a file whose path was checked before, so that nothing put in its place since is read.

use std::{
    ffi::OsStr,
    fs::File,
    io::{self, ErrorKind, Read as _},
    os::{
        fd::{AsFd, OwnedFd},
        unix::fs::MetadataExt as _,
    },
    path::Path,
};

use jarvis_contracts::{Json, TEXTS};
use rustix::{
    fs::{CWD, Mode, OFlags, openat},
    io::Errno,
    process::getuid,
};

/// Why a private file is not read, in the words Python has.
const PRIVATE: Json = TEXTS.at("private_file");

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

/// Opens the folder at `path`, an absolute one, to read what is in it. It follows no link on the way,
/// and every folder on it must be one that may be listed, as in Python.
pub fn open_folder(path: &Path) -> Result<OwnedFd, Errno> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let mut open = openat(CWD, "/", flags, Mode::empty())?;
    for name in path.iter().skip(1) {
        open = openat(&open, name, flags, Mode::empty())?;
    }
    Ok(open)
}

/// Whether a folder was not opened because a name on the way became a link or a file.
pub fn is_swapped(error: Errno) -> bool {
    matches!(error, Errno::LOOP | Errno::NOTDIR)
}

/// Opens the file at `path`, an absolute one, for reading. It follows no link on the way and never
/// waits for a pipe. Its folder is opened as by [`open_folder`]. With `single`, a file with a second name on disk is refused.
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

/// Reads the text of a file that only this user can read, such as a key. `None` when there is none.
/// It is opened once and checked through what was opened, so what is checked is what is read.
///
/// The error is of the kind `PermissionDenied` when the file is a link, no regular file, somebody
/// else's or open to others. A folder above it may be a link.
pub fn read_private(path: &Path) -> io::Result<Option<String>> {
    read_private_within(path, u64::MAX)
}

/// The same, for a file that is no longer than `longest` bytes. The error is of the kind
/// `FileTooLarge` when it is.
pub fn read_private_within(path: &Path, longest: u64) -> io::Result<Option<String>> {
    let refused = |kind, words: Json| {
        let said = words.words().replace("{path}", &path.to_string_lossy());
        io::Error::new(kind, said)
    };
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
    let file = match openat(CWD, path, flags, Mode::empty()) {
        Ok(file) => File::from(file),
        Err(Errno::NOENT) => return Ok(None),
        Err(Errno::LOOP) => {
            return Err(refused(ErrorKind::PermissionDenied, PRIVATE.at("link")));
        }
        Err(error) => return Err(error.into()),
    };
    let found = file.metadata()?;
    if !found.is_file() || found.uid() != getuid().as_raw() {
        return Err(refused(ErrorKind::PermissionDenied, PRIVATE.at("kind")));
    }
    if found.mode() & 0o077 != 0 {
        return Err(refused(ErrorKind::PermissionDenied, PRIVATE.at("open")));
    }
    if found.len() > longest {
        return Err(ErrorKind::FileTooLarge.into());
    }
    let mut text = String::new();
    match file.take(longest).read_to_string(&mut text) {
        Err(error) if error.kind() == ErrorKind::InvalidData => {
            Err(refused(ErrorKind::InvalidData, PRIVATE.at("text")))
        }
        read => read.map(|_| Some(text)),
    }
}

#[cfg(test)]
mod tests {
    use std::{
        fs::{self, Permissions},
        os::unix::fs::{PermissionsExt as _, symlink},
    };

    use rustix::fs::{FileType, mknodat};
    use serde_json::Value;

    use super::*;

    /// `tests/test_shared_files.py` holds `jarvis/secretfile.py` to the same cases.
    #[test]
    fn a_private_file_is_read_as_the_shared_cases_say() {
        let cases = include_str!("../../../contracts/cases/private_files.json");
        let cases: Value = serde_json::from_str(cases).unwrap();
        for case in cases["reads"].as_array().unwrap() {
            let home = tempfile::tempdir().unwrap();
            for (name, kind) in case["before"].as_object().unwrap() {
                let (path, kind) = (home.path().join(name), kind.as_str().unwrap());
                if let Some(target) = kind.strip_prefix("-> ") {
                    symlink(home.path().join(target), &path).unwrap();
                    continue;
                }
                if name.ends_with('/') {
                    fs::create_dir(&path).unwrap();
                } else {
                    fs::write(&path, "old").unwrap();
                }
                let mode = u32::from_str_radix(kind, 8).unwrap();
                fs::set_permissions(&path, Permissions::from_mode(mode)).unwrap();
            }
            let path = home.path().join(case["path"].as_str().unwrap());
            match read_private(&path) {
                Ok(text) => assert_eq!(case["read"], Value::from(text), "{case}"),
                Err(error) => {
                    let texts = include_str!("../../../contracts/texts.json");
                    let texts: Value = serde_json::from_str(texts).unwrap();
                    let why = &texts["private_file"][case["refused"].as_str().unwrap()];
                    let why = why.as_str().unwrap();
                    assert_eq!(error.kind(), ErrorKind::PermissionDenied, "{case}");
                    assert_eq!(
                        error.to_string(),
                        why.replace("{path}", path.to_str().unwrap())
                    );
                }
            }
        }
    }

    #[test]
    fn only_a_file_of_one_name_is_opened_and_through_no_link() {
        let home = tempfile::tempdir().unwrap();
        let at = |name: &str| home.path().join(name);
        fs::create_dir(at("real")).unwrap();
        fs::write(at("real/a.md"), "words").unwrap();
        let opened = open_regular(&at("real/a.md"), true).unwrap();
        assert_eq!(io::read_to_string(opened).unwrap(), "words");

        symlink(at("real/a.md"), at("a.md")).unwrap();
        symlink(at("real"), at("link")).unwrap();
        // To open a pipe for reading waits for a writer.
        mknodat(CWD, at("pipe"), FileType::Fifo, Mode::RUSR, 0).unwrap();
        for (name, why) in [
            ("none.md", Refusal::Missing),
            ("none/a.md", Refusal::Missing),
            ("real", Refusal::Folder),
            ("/", Refusal::Folder),
            ("pipe", Refusal::NotRegular),
            ("a.md", Refusal::Unopened),
            ("link/a.md", Refusal::Swapped),
        ] {
            assert_eq!(open_regular(&at(name), false).unwrap_err(), why, "{name}");
        }

        fs::hard_link(at("real/a.md"), at("second.md")).unwrap();
        let refused = open_regular(&at("second.md"), true).unwrap_err();
        assert_eq!(refused, Refusal::Linked);
        open_regular(&at("second.md"), false).unwrap();
    }

    #[test]
    fn a_private_file_is_read_up_to_its_longest() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("file");
        fs::write(&path, "four").unwrap();
        fs::set_permissions(&path, Permissions::from_mode(0o600)).unwrap();
        assert_eq!(read_private_within(&path, 4).unwrap().unwrap(), "four");
        let error = read_private_within(&path, 3).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::FileTooLarge);
    }

    #[test]
    fn a_private_file_that_is_no_text_is_said_to_be_none() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("file");
        fs::write(&path, b"\xff\xfe").unwrap();
        fs::set_permissions(&path, Permissions::from_mode(0o600)).unwrap();
        let error = read_private(&path).unwrap_err();
        assert_eq!(error.kind(), ErrorKind::InvalidData);
        assert!(error.to_string().ends_with("is not text"));
    }
}
