//! A private JSON file with a version, as Python's `statefile.py` keeps it.
//!
//! A file that cannot be used is never written over or deleted. It gets another name,
//! `<name>.bad-<time>`, and of those the newest few stay.

use std::{fs, io, os::unix::fs::PermissionsExt as _, path::Path};

use jarvis_program::log::{Event, Level};
use jiff::Timestamp;
use serde_json::{Map, Value};

use crate::files::{PRIVATE, read_private, write_private};

/// Larger, and it is not Jarvis's file.
const LARGEST: u64 = 32 << 20;
/// How many files that could not be used are kept.
const KEPT: usize = 3;
const MARK: &str = ".bad-";

pub(crate) struct StateFile {
    pub path: String,
    /// The one version this reads. A file without one is of the first.
    pub version: u64,
}

enum Found {
    Nothing,
    State(Map<String, Value>),
    /// It is damaged, or a newer Jarvis wrote it.
    Unusable,
    /// Somebody else's, a link, or one that others can read.
    Unread,
}

impl StateFile {
    /// What the file holds. `None` when it is not there or cannot be used.
    pub fn read(&self) -> Option<Map<String, Value>> {
        match self.found() {
            Found::State(state) => Some(state),
            Found::Unusable => {
                // One that cannot be moved stays, and `write` says so, too.
                let _ = self.set_aside();
                None
            }
            Found::Unread => {
                self.note("A state file could not be read, so it is not used", None);
                None
            }
            Found::Nothing => None,
        }
    }

    /// # Errors
    ///
    /// What is there cannot be used and not be moved, or the new file cannot be written.
    pub fn write(&self, mut state: Map<String, Value>) -> io::Result<()> {
        self.make_way()?;
        state.insert("version".into(), self.version.into());
        write_private(&self.path, &Value::Object(state).to_string())
    }

    /// Deletes the file, if there is one.
    ///
    /// # Errors
    ///
    /// What is there cannot be used and not be moved, or not be deleted.
    pub fn remove(&self) -> io::Result<()> {
        self.make_way()?;
        match fs::remove_file(&self.path) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => Err(error),
            _ => Ok(()),
        }
    }

    fn found(&self) -> Found {
        match fs::symlink_metadata(&self.path) {
            Ok(found) if found.len() > LARGEST => return Found::Unusable,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Found::Nothing,
            _ => {}
        }
        let text = match read_private(&self.path) {
            Ok(Some(text)) => text,
            Ok(None) => return Found::Nothing,
            Err(_) => return Found::Unread,
        };
        let state = serde_json::from_str(&text).ok();
        let state = state.filter(|state: &Map<String, Value>| {
            let version = state.get("version");
            version.is_none_or(|version| version.as_u64() == Some(self.version))
        });
        state.map_or(Found::Unusable, Found::State)
    }

    fn make_way(&self) -> io::Result<()> {
        match self.found() {
            Found::Nothing | Found::State(_) => Ok(()),
            Found::Unusable | Found::Unread => self.set_aside(),
        }
    }

    /// Writes to the log what became of a file that cannot be used.
    fn note(&self, what: &'static str, why: Option<&io::Error>) {
        let name = Path::new(&self.path).file_name().unwrap_or_default();
        let mut event = Event::new(Level::Warning, "services.state_unused", what);
        event = event.code("file", name.to_string_lossy());
        if let Some(why) = why {
            event = event.error(format!("{:?}", why.kind()));
        }
        event.write();
    }

    fn set_aside(&self) -> io::Result<()> {
        let moved = self.moved_aside();
        match &moved {
            Ok(()) => self.note(
                "A state file could not be used, so it was kept under another name",
                None,
            ),
            Err(why) => self.note(
                "A state file could not be used, nor be kept under another name",
                Some(why),
            ),
        }
        moved
    }

    fn moved_aside(&self) -> io::Result<()> {
        let path = Path::new(&self.path);
        if fs::symlink_metadata(path)?.is_dir() {
            return Err(io::ErrorKind::IsADirectory.into());
        }
        let now = Timestamp::now();
        let second = now.strftime("%Y%m%dT%H%M%SZ");
        let nanosecond = now.subsec_nanosecond();
        let aside = format!("{}{MARK}{second}-{nanosecond:09}", self.path);
        fs::rename(path, &aside)?;
        if fs::symlink_metadata(&aside)?.is_file() {
            let _ = fs::set_permissions(&aside, fs::Permissions::from_mode(PRIVATE));
        }
        self.prune();
        Ok(())
    }

    /// Deletes all but the newest of the files that were set aside.
    fn prune(&self) {
        let start = format!("{}{MARK}", self.path);
        let folder = Path::new(&self.path).parent().unwrap_or(Path::new("/"));
        let entries = fs::read_dir(folder).into_iter().flatten().flatten();
        let mut aside: Vec<_> = entries
            .map(|entry| entry.path())
            .filter(|path| {
                path.as_os_str()
                    .as_encoded_bytes()
                    .starts_with(start.as_bytes())
            })
            .collect();
        aside.sort();
        let old = aside.len().saturating_sub(KEPT);
        for path in &aside[..old] {
            let _ = fs::remove_file(path);
        }
    }
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::symlink;

    use serde_json::json;

    use super::*;

    fn names(folder: &Path) -> Vec<String> {
        let names = fs::read_dir(folder).unwrap();
        let names = names.map(|entry| entry.unwrap().file_name().into_string().unwrap());
        let mut names: Vec<_> = names.collect();
        names.sort();
        names
    }

    #[test]
    fn what_cannot_be_used_is_kept_under_another_name() {
        let folder = tempfile::tempdir().unwrap();
        let path = folder.path().join("state.json");
        let file = StateFile {
            path: path.to_str().unwrap().to_owned(),
            version: 1,
        };
        let state = json!({"a": [1]}).as_object().unwrap().clone();
        assert!(file.read().is_none());
        file.remove().unwrap();
        file.write(state).unwrap();
        assert_eq!(file.read().unwrap()["a"], json!([1]));
        assert_eq!(
            fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );

        // Damaged, and of a newer Jarvis: set aside as soon as it is read.
        for text in ["{", "[]", r#"{"version": 2}"#, r#"{"version": true}"#] {
            write_private(&file.path, text).unwrap();
            assert!(file.read().is_none(), "{text}");
            assert!(!path.exists(), "{text}");
        }
        let aside = names(folder.path());
        assert_eq!(aside.len(), 3, "{aside:?}");
        assert!(
            aside
                .iter()
                .all(|name| name.starts_with("state.json.bad-20"))
        );
        let newest = fs::read_to_string(folder.path().join(&aside[2])).unwrap();
        assert_eq!(newest, r#"{"version": true}"#);

        // Not for others to have written: it stays until its name is needed.
        fs::write(folder.path().join("elsewhere"), r#"{"a": 1}"#).unwrap();
        symlink("elsewhere", &path).unwrap();
        assert!(file.read().is_none());
        assert!(path.is_symlink());
        file.remove().unwrap();
        assert!(!path.is_symlink());
        assert_eq!(
            fs::read_to_string(folder.path().join("elsewhere")).unwrap(),
            r#"{"a": 1}"#
        );

        // A folder cannot be moved out of the way.
        fs::create_dir(&path).unwrap();
        assert!(file.write(Map::new()).is_err());
        assert!(path.is_dir());
    }
}
