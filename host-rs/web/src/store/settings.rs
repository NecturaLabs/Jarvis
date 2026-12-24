//! How Jarvis Web looks and behaves for one account: a small JSON file in the account's folder.
//!
//! Whoever changes it holds the folder's lock, here as in `webchat/webprefs.py`. A file that is not as
//! Jarvis writes it is set aside, and the account starts from the defaults.

use std::{
    collections::HashMap,
    fs::{self, DirBuilder, File},
    io,
    os::unix::fs::DirBuilderExt as _,
    path::{Path, PathBuf},
};

use jarvis_program::pyjson;
use jarvis_system::state::{State, Unread};
use rustix::fs::{FlockOperation, flock};
use serde_json::{Map, Value};

const NAME: &str = "web-preferences.json";
const VERSION: u64 = 1;

/// Each setting with the values it may have.
pub type Choices = HashMap<String, Vec<Value>>;

fn known(choices: &Choices, name: &str, value: &Value) -> bool {
    choices
        .get(name)
        .is_some_and(|values| values.contains(value))
}

fn at(folder: &Path) -> PathBuf {
    folder.join(NAME)
}

/// What the account chose. Empty when it never chose anything, and when that cannot be read.
pub fn read(folder: &Path, choices: &Choices) -> Map<String, Value> {
    let path = at(folder);
    let file = State {
        path: &path,
        version: VERSION,
    };
    let kept = file.look().or_else(|| read_alone(folder, &file));
    chosen_of(kept, choices)
}

/// Looks once more with the folder's lock, as somebody may have put a good file there, and only then
/// sets aside one that cannot be used.
fn read_alone(folder: &Path, file: &State<'_>) -> Option<Map<String, Value>> {
    let missing = fs::symlink_metadata(file.path);
    if missing.is_err_and(|why| why.kind() == io::ErrorKind::NotFound) {
        return None;
    }
    let _alone = alone(folder).ok()?;
    file.read().unwrap_or_else(|why| {
        if matches!(why, Unread::Newer) {
            let _ = file.set_aside(); // what cannot be moved is not written over either
        }
        None
    })
}

/// Holds the folder until the file it gives is closed.
fn alone(folder: &Path) -> io::Result<File> {
    let alone = File::open(folder)?;
    flock(&alone, FlockOperation::LockExclusive)?;
    Ok(alone)
}

fn chosen_of(kept: Option<Map<String, Value>>, choices: &Choices) -> Map<String, Value> {
    let mut kept = kept.unwrap_or_default();
    kept.retain(|name, value| known(choices, name, value));
    kept
}

/// Keeps what was chosen and returns all of it, or `None` when it is not a choice there is.
pub fn change(
    folder: &Path,
    choices: &Choices,
    chosen: &Value,
) -> io::Result<Option<Map<String, Value>>> {
    let chosen = chosen.as_object().filter(|chosen| {
        let mut chosen = chosen.iter();
        chosen.all(|(name, value)| known(choices, name, value))
    });
    let Some(chosen) = chosen else {
        return Ok(None);
    };
    DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(folder)?;
    let _alone = alone(folder)?;
    let path = at(folder);
    let file = State {
        path: &path,
        version: VERSION,
    };
    let mut kept = chosen_of(file.begin()?, choices);
    kept.extend(chosen.clone());
    let mut written = kept.clone();
    written.insert("version".to_owned(), VERSION.into());
    file.write_text(pyjson::dumps(&Value::Object(written)).as_bytes())?;
    Ok(Some(kept))
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::{MetadataExt as _, PermissionsExt};

    use serde_json::json;

    use super::*;

    #[test]
    fn a_choice_is_kept_and_an_odd_file_is_set_aside() {
        let folder =
            std::env::temp_dir().join(format!("jarvis-web-{}", super::super::token().unwrap()));
        let choices: Choices = serde_json::from_value(json!({
            "theme": ["light", "dark"], "quiet": [true, false],
        }))
        .unwrap();
        assert!(read(&folder, &choices).is_empty());
        for odd in [
            json!({"theme": 1}),
            json!({"quiet": 1}),
            json!({"x": true}),
            json!([]),
        ] {
            assert_eq!(change(&folder, &choices, &odd).unwrap(), None);
        }
        assert!(!folder.exists(), "nothing was chosen");
        change(&folder, &choices, &json!({"theme": "dark"})).unwrap();
        assert_eq!(folder.metadata().unwrap().mode() & 0o777, 0o700);
        let kept = change(&folder, &choices, &json!({"quiet": true})).unwrap();
        let both = json!({"theme": "dark", "quiet": true});
        assert_eq!(kept, both.as_object().cloned());
        assert_eq!(Some(read(&folder, &choices)), kept);
        let file = folder.join(NAME);
        let words = std::fs::read_to_string(&file).unwrap();
        assert_eq!(words, r#"{"theme": "dark", "quiet": true, "version": 1}"#);
        assert_eq!(file.metadata().unwrap().mode() & 0o777, 0o600);
        assert_eq!(std::fs::read_dir(&folder).unwrap().count(), 1);
        let aside = || -> Vec<_> {
            let names = std::fs::read_dir(&folder).unwrap();
            let names = names.map(|entry| entry.unwrap().path());
            let mut aside: Vec<_> = names.filter(|path| *path != file).collect();
            aside.sort();
            aside
        };
        for odd in [r#"{"version": 2}"#, r#"{"version": true}"#, "[]", "{"] {
            std::fs::write(&file, odd).unwrap();
            if odd != "[]" {
                assert!(read(&folder, &choices).is_empty());
                assert!(!file.exists());
            }
            let kept = change(&folder, &choices, &json!({"quiet": true})).unwrap();
            assert_eq!(kept, json!({"quiet": true}).as_object().cloned());
            let last = aside().pop().unwrap();
            assert_eq!(std::fs::read_to_string(last).unwrap(), odd);
        }
        assert_eq!(aside().len(), 3, "the newest");
        // One that others can read stays where it is until something else takes its place.
        std::fs::write(&file, r#"{"theme": "dark"}"#).unwrap();
        std::fs::set_permissions(&file, PermissionsExt::from_mode(0o644)).unwrap();
        assert!(read(&folder, &choices).is_empty());
        assert!(file.exists());
        let kept = change(&folder, &choices, &json!({"quiet": false})).unwrap();
        assert_eq!(kept, json!({"quiet": false}).as_object().cloned());
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn a_damaged_file_waits_for_whoever_changes_it() {
        let name = format!("jarvis-web-{}", super::super::token().unwrap());
        let folder = std::env::temp_dir().join(name);
        let choices: Choices = serde_json::from_value(json!({"quiet": [true, false]})).unwrap();
        change(&folder, &choices, &json!({"quiet": true})).unwrap();
        let file = folder.join(NAME);
        let good = std::fs::read(&file).unwrap();
        for odd in ["{", r#"{"version": 2}"#] {
            std::fs::write(&file, odd).unwrap();
            let alone = alone(&folder).unwrap();
            let kept = std::thread::scope(|scope| {
                let reads = scope.spawn(|| read(&folder, &choices));
                std::thread::sleep(std::time::Duration::from_millis(200));
                assert_eq!(std::fs::read_to_string(&file).unwrap(), odd, "it was moved");
                std::fs::write(&file, &good).unwrap();
                drop(alone);
                reads.join().unwrap()
            });
            assert_eq!(kept, json!({"quiet": true}).as_object().cloned().unwrap());
        }
        std::fs::remove_dir_all(folder).unwrap();
    }
}
