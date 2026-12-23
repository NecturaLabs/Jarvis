//! A private JSON file with a version that Jarvis keeps, as Python's `statefile.py` keeps it.
//!
//! A file that cannot be used is never written over or deleted. A damaged one gets another name,
//! `<name>.bad-<time>`, and of those the newest few stay. One that cannot be read, or that a newer Jarvis
//! wrote, stays where it is.

use std::{
    ffi::{OsStr, OsString},
    fs::{self, File, Permissions, TryLockError},
    io::{self, Read as _, Write as _},
    os::unix::fs::{MetadataExt as _, OpenOptionsExt as _, PermissionsExt as _},
    path::{Path, PathBuf},
    thread,
    time::Duration,
};

use jiff::Timestamp;
use rustix::fs::{AtFlags, CWD, Mode, OFlags, linkat, openat};
use serde::Serialize;
use serde_json::{Map, Value, ser::PrettyFormatter};

use crate::{folder, until::Until};

/// Larger, and it is not Jarvis's file.
const LARGEST: u64 = 32 << 20;
/// How many files that could not be used are kept.
const KEPT: usize = 3;
const MARK: &str = ".bad-";
const PRIVATE: u32 = 0o600;
/// Between two tries for a lock.
const LOOK: Duration = Duration::from_millis(10);

#[derive(Clone, Copy)]
pub struct State<'a> {
    pub path: &'a Path,
    /// The one version this reads. A file without one is of the first.
    pub version: u64,
}

/// Why nobody knows what a file holds. It stays as it is.
#[derive(Debug)]
pub enum Unread {
    /// Somebody else's, a link, one that others can read, or one that the disk does not give.
    Unreadable(io::Error),
    /// A newer Jarvis wrote it.
    Newer,
}

enum Wrong {
    Damaged,
    Unread(Unread),
}

impl From<io::Error> for Wrong {
    fn from(error: io::Error) -> Self {
        Self::Unread(Unread::Unreadable(error))
    }
}

/// The lock on a file, for as long as this is kept. It is on a file of its own beside it, which nobody
/// removes, so that everybody who changes the file has the same one.
#[derive(Debug)]
pub struct Lock(#[expect(dead_code, reason = "it unlocks when it closes")] File);

impl State<'_> {
    /// Waits for the lock until then, or gives nothing. Python takes the same one.
    pub fn lock(&self, until: Until) -> io::Result<Option<Lock>> {
        if let Some(within) = self.path.parent() {
            folder::make(within)?;
        }
        let flags = OFlags::RDWR | OFlags::CREATE | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        let private = Mode::from_raw_mode(PRIVATE);
        let file = File::from(openat(CWD, self.beside(".lock"), flags, private)?);
        loop {
            match file.try_lock() {
                Ok(()) => return Ok(Some(Lock(file))),
                Err(TryLockError::Error(error)) => return Err(error),
                Err(TryLockError::WouldBlock) if until.is_over() => return Ok(None),
                Err(TryLockError::WouldBlock) => thread::sleep(LOOK),
            }
        }
    }

    /// What the file holds: nothing when there is none, or when it was damaged and is set aside.
    pub fn read(&self) -> Result<Option<Map<String, Value>>, Unread> {
        match self.found() {
            Ok(found) => Ok(found),
            Err(Wrong::Damaged) => {
                // One that cannot be moved stays, and `write` says so.
                let _ = self.set_aside();
                Ok(None)
            }
            Err(Wrong::Unread(why)) => Err(why),
        }
    }

    /// The same for a reader without the lock: nothing also when the file cannot be used, which stays where it
    /// is. Another program may have put a good one in its place by now. `write` and `remove` set it aside.
    pub fn look(&self) -> Option<Map<String, Value>> {
        self.found().ok().flatten()
    }

    /// What a change starts from, for whoever holds the lock. One that cannot be used is looked at again, as
    /// a reading may fail for a moment, and then set aside at once: nothing that a change did not see is
    /// written over.
    pub fn begin(&self) -> io::Result<Option<Map<String, Value>>> {
        if let Ok(found) = self.found().or_else(|_| self.found()) {
            return Ok(found);
        }
        self.set_aside()?;
        Ok(None)
    }

    /// Replaces the file whole, so that a reader sees the old one or the new one. `state` says its version.
    pub fn write(&self, state: &impl Serialize) -> io::Result<()> {
        let mut text = Vec::new();
        let form = PrettyFormatter::with_indent(b" ");
        state.serialize(&mut serde_json::Serializer::with_formatter(&mut text, form))?;
        self.write_text(&text)
    }

    /// The same for a file that has a form of its own.
    pub fn write_text(&self, text: &[u8]) -> io::Result<()> {
        if self.found().is_err() {
            self.set_aside()?;
        }
        let within = self.path.parent().unwrap_or(Path::new("/"));
        let mut name = OsString::from(".");
        name.push(self.name());
        name.push(format!(".{:016x}.tmp", folder::chance()?));
        let new = within.join(name);
        let mut file = File::options()
            .write(true)
            .create_new(true)
            .mode(PRIVATE)
            .open(&new)?;
        let written = file
            .write_all(text)
            .and_then(|()| file.sync_all())
            .and_then(|()| fs::rename(&new, self.path));
        if written.is_err() {
            let _ = fs::remove_file(&new); // what counts is the error
        }
        written
    }

    /// Deletes the file, if there is one. One that cannot be used gets another name instead.
    pub fn remove(&self) -> io::Result<()> {
        if self.found().is_err() {
            return self.set_aside();
        }
        match fs::remove_file(self.path) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
            done => done,
        }
    }

    fn name(&self) -> &OsStr {
        self.path.file_name().unwrap_or_default()
    }

    fn beside(&self, more: &str) -> PathBuf {
        let mut path = self.path.as_os_str().to_owned();
        path.push(more);
        path.into()
    }

    fn found(&self) -> Result<Option<Map<String, Value>>, Wrong> {
        let is_missing = |error: &io::Error| error.kind() == io::ErrorKind::NotFound;
        match fs::symlink_metadata(self.path) {
            Ok(found) if found.len() > LARGEST => return Err(Wrong::Damaged),
            Err(error) if is_missing(&error) => return Ok(None),
            found => found?,
        };
        let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
        let file = match openat(CWD, self.path, flags, Mode::empty()).map_err(io::Error::from) {
            Err(error) if is_missing(&error) => return Ok(None),
            file => File::from(file?),
        };
        let found = file.metadata()?;
        let is_users = found.uid() == rustix::process::geteuid().as_raw();
        if !found.is_file() || !is_users || found.mode() & 0o077 != 0 {
            return Err(io::Error::from(io::ErrorKind::PermissionDenied).into());
        }
        let mut text = String::new();
        file.take(LARGEST).read_to_string(&mut text)?;
        let state: Map<String, Value> = serde_json::from_str(&text)
            .or_else(|_| serde_json::from_str(&without_names(&text)))
            .map_err(|_| Wrong::Damaged)?;
        match state.get("version").map_or(Some(1), Value::as_u64) {
            Some(version) if version > self.version => Err(Wrong::Unread(Unread::Newer)),
            Some(version) if version == self.version => Ok(Some(state)),
            _ => Err(Wrong::Damaged),
        }
    }

    /// Gives the file another name, `<name>.bad-<time>`, so that a new one can be made.
    pub fn set_aside(&self) -> io::Result<()> {
        if fs::symlink_metadata(self.path)?.is_dir() {
            return Err(io::ErrorKind::IsADirectory.into());
        }
        let aside = self.aside();
        fs::rename(self.path, &aside)?;
        if fs::symlink_metadata(&aside).is_ok_and(|found| found.is_file()) {
            let _ = fs::set_permissions(&aside, Permissions::from_mode(PRIVATE));
        }
        self.prune();
        Ok(())
    }

    /// Keeps the file as it is now under such a name too, for a write that leaves something of it out.
    pub fn keep_copy(&self) -> io::Result<PathBuf> {
        let aside = self.aside();
        linkat(CWD, self.path, CWD, &aside, AtFlags::empty())?;
        self.prune();
        Ok(aside)
    }

    /// A name of its own: the second, and then its nanoseconds.
    fn aside(&self) -> PathBuf {
        let now = Timestamp::now();
        let (second, part) = (now.strftime("%Y%m%dT%H%M%SZ"), now.subsec_nanosecond());
        self.beside(&format!("{MARK}{second}-{part:09}"))
    }

    /// Deletes all but the newest of the files that were set aside.
    fn prune(&self) {
        let start = self.beside(MARK);
        let within = self.path.parent().unwrap_or(Path::new("/"));
        let entries = fs::read_dir(within).into_iter().flatten().flatten();
        let is_aside = |path: &PathBuf| {
            let path = path.as_os_str().as_encoded_bytes();
            path.starts_with(start.as_os_str().as_encoded_bytes())
        };
        let mut aside: Vec<_> = entries.map(|entry| entry.path()).filter(is_aside).collect();
        aside.sort();
        for path in aside.iter().rev().skip(KEPT) {
            let _ = fs::remove_file(path);
        }
    }
}

/// The text with nothing in the place of `NaN` and `Infinity`, which Python reads as numbers. So one such entry
/// is damaged, and not the whole file.
fn without_names(text: &str) -> String {
    let mut parts = Vec::new();
    let (mut start, mut is_string, mut is_escaped) = (0, false, false);
    for (at, byte) in text.bytes().enumerate() {
        if is_escaped {
            is_escaped = false;
        } else if is_string && byte == b'\\' {
            is_escaped = true;
        } else if byte == b'"' {
            parts.push((is_string, &text[start..at]));
            (start, is_string) = (at, !is_string);
        }
    }
    parts.push((is_string, &text[start..]));
    let clean = |(is_string, part): (bool, &str)| {
        if is_string {
            return part.to_owned();
        }
        ["-Infinity", "Infinity", "NaN"]
            .iter()
            .fold(part.to_owned(), |part, name| part.replace(name, "null"))
    };
    parts.into_iter().map(clean).collect()
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::os::unix::fs::symlink;

    use serde_json::json;

    use super::*;
    use crate::folder::Private;

    fn names(folder: &Path) -> Vec<String> {
        let names = fs::read_dir(folder).unwrap();
        let names = names.map(|entry| entry.unwrap().file_name().into_string().unwrap());
        let mut names: Vec<_> = names.collect();
        names.sort();
        names
    }

    fn keep(path: &Path, text: &str) {
        fs::write(path, text).unwrap();
        fs::set_permissions(path, Permissions::from_mode(PRIVATE)).unwrap();
    }

    #[test]
    fn a_damaged_file_is_kept_under_another_name() {
        let folder = Private::new(&std::env::temp_dir(), "jarvis-system-").unwrap();
        let path = folder.path().join("state.json");
        let state = State {
            path: &path,
            version: 1,
        };
        assert!(state.read().unwrap().is_none());
        state.write(&json!({"a": [1], "version": 1})).unwrap();
        let mode = fs::metadata(&path).unwrap().mode();
        assert_eq!(mode & 0o777, PRIVATE);
        assert_eq!(state.read().unwrap().unwrap()["a"], json!([1]));

        for text in ["{", "[]", r#"{"version": 0}"#, r#"{"version": true}"#] {
            keep(&path, text);
            assert!(state.read().unwrap().is_none(), "{text}");
            assert!(!path.exists(), "{text}");
        }
        let aside = names(folder.path());
        assert_eq!(aside.len(), KEPT, "{aside:?}");
        let newest = fs::read_to_string(folder.path().join(&aside[2])).unwrap();
        assert_eq!(newest, r#"{"version": true}"#);
    }

    #[test]
    fn a_number_that_only_python_has_is_nothing_and_the_rest_stays() {
        let text = r#"{"a": [NaN, -Infinity], "b\\": Infinity, "NaN \" Infinity": 1}"#;
        let state: Value = serde_json::from_str(&without_names(text)).unwrap();
        assert_eq!(
            state,
            json!({"a": [null, null], "b\\": null, "NaN \" Infinity": 1})
        );
    }

    #[test]
    fn a_file_that_cannot_be_read_stays() {
        let folder = Private::new(&std::env::temp_dir(), "jarvis-system-").unwrap();
        let path = folder.path().join("state.json");
        let state = State {
            path: &path,
            version: 1,
        };
        keep(&path, r#"{"version": 2}"#);
        assert!(matches!(state.read(), Err(Unread::Newer)));
        fs::set_permissions(&path, Permissions::from_mode(0o644)).unwrap();
        assert!(matches!(state.read(), Err(Unread::Unreadable(_))));
        fs::rename(&path, folder.path().join("elsewhere")).unwrap();
        symlink("elsewhere", &path).unwrap();
        assert!(matches!(state.read(), Err(Unread::Unreadable(_))));
        assert_eq!(names(folder.path()), ["elsewhere", "state.json"]);
        // Nor is one through a link that could be read by its own name.
        keep(&folder.path().join("elsewhere"), r#"{"version": 1}"#);
        assert!(matches!(state.read(), Err(Unread::Unreadable(_))));
        keep(&folder.path().join("elsewhere"), r#"{"version": 2}"#);
        // Its name is taken by what is written, and what was there gets another one.
        state.write(&json!({"version": 1})).unwrap();
        assert_eq!(names(folder.path()).len(), 3);
        let kept = fs::read_to_string(folder.path().join("elsewhere")).unwrap();
        assert_eq!(kept, r#"{"version": 2}"#);
    }

    #[test]
    fn a_file_is_deleted_only_when_it_can_be_used() {
        let folder = Private::new(&std::env::temp_dir(), "jarvis-system-").unwrap();
        let path = folder.path().join("state.json");
        let state = State {
            path: &path,
            version: 1,
        };
        state.remove().unwrap(); // there is none
        for (text, kept) in [("{}", 0), ("{", 1), (r#"{"version": 2}"#, 2)] {
            keep(&path, text);
            state.remove().unwrap();
            assert!(!path.exists(), "{text}");
            assert_eq!(names(folder.path()).len(), kept, "{text}");
        }
        fs::create_dir(&path).unwrap();
        assert!(state.remove().is_err());
        assert!(path.exists());
    }

    #[test]
    fn a_change_starts_with_an_unusable_file_out_of_the_way() {
        let folder = Private::new(&std::env::temp_dir(), "jarvis-system-").unwrap();
        let path = folder.path().join("state.json");
        let state = State {
            path: &path,
            version: 1,
        };
        assert!(state.begin().unwrap().is_none()); // there is none
        keep(&path, r#"{"a": 1}"#);
        assert_eq!(state.begin().unwrap().unwrap()["a"], json!(1));
        assert!(path.exists());
        for (text, kept) in [("{", 1), (r#"{"version": 2}"#, 2)] {
            keep(&path, text);
            assert!(state.begin().unwrap().is_none(), "{text}");
            assert!(!path.exists(), "{text}");
            assert_eq!(names(folder.path()).len(), kept, "{text}");
        }
        fs::create_dir(&path).unwrap();
        assert!(state.begin().is_err());
        assert!(path.exists());
    }

    #[test]
    fn a_lock_is_waited_for_only_so_long() {
        let folder = Private::new(&std::env::temp_dir(), "jarvis-system-").unwrap();
        let path = folder.path().join("made/state.json");
        let state = State {
            path: &path,
            version: 1,
        };
        let soon = || Until::after(Duration::from_millis(50));
        let held = state.lock(soon()).unwrap();
        assert!(held.is_some());
        assert!(state.lock(soon()).unwrap().is_none());
        drop(held);
        assert!(state.lock(soon()).unwrap().is_some());
    }
}
