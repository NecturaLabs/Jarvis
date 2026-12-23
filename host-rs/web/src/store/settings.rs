//! How Jarvis Web looks and behaves for one account: a small JSON file in the account's folder.
//!
//! Whoever changes it holds the folder's lock, here as in `webchat/webprefs.py`. A folder that is
//! not there yet, or a file that is not as Jarvis writes it, is the Python server's to make right.

use std::{
    collections::HashMap,
    fs::File,
    io::{Read as _, Write as _},
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::Path,
};

use anyhow::{Context as _, ensure};
use jarvis_program::pyjson;
use rustix::fs::{FlockOperation, OFlags, flock};
use serde_json::{Map, Value};

use super::{hex, random};

const NAME: &str = "web-preferences.json";
const VERSION: i64 = 1;
const LARGEST: u64 = 1024 * 1024;

/// Each setting with the values it may have.
pub type Choices = HashMap<String, Vec<Value>>;

fn known(choices: &Choices, name: &str, value: &Value) -> bool {
    choices
        .get(name)
        .is_some_and(|values| values.contains(value))
}

/// What the account chose. Empty when it never chose anything.
pub fn read(folder: &Path, choices: &Choices) -> anyhow::Result<Map<String, Value>> {
    let flags = OFlags::NOFOLLOW | OFlags::NONBLOCK;
    let file = File::options()
        .read(true)
        .custom_flags(flags.bits().cast_signed())
        .open(folder.join(NAME));
    let file = match file {
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Map::new()),
        file => file?,
    };
    let info = file.metadata()?;
    let private = info.mode() & 0o077 == 0 && info.uid() == rustix::process::getuid().as_raw();
    ensure!(info.is_file() && private, "not a private file");
    let mut words = Vec::new();
    file.take(LARGEST + 1).read_to_end(&mut words)?;
    ensure!(words.len() as u64 <= LARGEST, "too large");
    let mut kept: Map<String, Value> = serde_json::from_slice(&words)?;
    let version = kept.get("version").map_or(Some(VERSION), Value::as_i64);
    ensure!(version == Some(VERSION), "another version");
    kept.retain(|name, value| known(choices, name, value));
    Ok(kept)
}

/// Keeps what was chosen and returns all of it, or `None` when it is not a choice there is.
pub fn change(
    folder: &Path,
    choices: &Choices,
    chosen: &Value,
) -> anyhow::Result<Option<Map<String, Value>>> {
    let chosen = chosen.as_object().filter(|chosen| {
        let mut chosen = chosen.iter();
        chosen.all(|(name, value)| known(choices, name, value))
    });
    let Some(chosen) = chosen else {
        return Ok(None);
    };
    let alone = File::open(folder)?;
    flock(&alone, FlockOperation::LockExclusive)?;
    let mut kept = read(folder, choices)?;
    kept.extend(chosen.clone());
    let mut written = kept.clone();
    written.insert("version".to_owned(), VERSION.into());
    write(folder, &pyjson::dumps(&Value::Object(written)))?;
    Ok(Some(kept))
}

/// Replaces the file whole, so that a reader sees the old one or the new one.
fn write(folder: &Path, words: &str) -> anyhow::Result<()> {
    let new = folder.join(format!(".{NAME}.{}.tmp", hex(&random::<8>()?)));
    let mut file = File::options()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&new)?;
    let written = file
        .write_all(words.as_bytes())
        .and_then(|()| file.sync_all())
        .and_then(|()| std::fs::rename(&new, folder.join(NAME)));
    if written.is_err() {
        let _ = std::fs::remove_file(&new); // what counts is the error
    }
    written.context("not written")
}

#[cfg(test)]
mod tests {
    use std::os::unix::fs::PermissionsExt;

    use serde_json::json;

    use super::*;

    #[test]
    fn a_choice_is_kept_and_an_odd_file_is_left_alone() {
        let folder =
            std::env::temp_dir().join(format!("jarvis-web-{}", super::super::token().unwrap()));
        let choices: Choices = serde_json::from_value(json!({
            "theme": ["light", "dark"], "quiet": [true, false],
        }))
        .unwrap();
        assert!(change(&folder, &choices, &json!({"theme": "dark"})).is_err());
        std::fs::create_dir(&folder).unwrap();
        assert!(read(&folder, &choices).unwrap().is_empty());
        for odd in [
            json!({"theme": 1}),
            json!({"quiet": 1}),
            json!({"x": true}),
            json!([]),
        ] {
            assert_eq!(change(&folder, &choices, &odd).unwrap(), None);
        }
        change(&folder, &choices, &json!({"theme": "dark"})).unwrap();
        let kept = change(&folder, &choices, &json!({"quiet": true})).unwrap();
        assert_eq!(
            kept,
            json!({"theme": "dark", "quiet": true}).as_object().cloned()
        );
        let file = folder.join(NAME);
        let words = std::fs::read_to_string(&file).unwrap();
        assert_eq!(words, r#"{"theme": "dark", "quiet": true, "version": 1}"#);
        assert_eq!(file.metadata().unwrap().mode() & 0o777, 0o600);
        assert_eq!(std::fs::read_dir(&folder).unwrap().count(), 1);
        for odd in [r#"{"version": 2}"#, r#"{"version": true}"#, "[]", "{"] {
            std::fs::write(&file, odd).unwrap();
            assert!(change(&folder, &choices, &json!({"quiet": true})).is_err());
            assert_eq!(std::fs::read_to_string(&file).unwrap(), odd);
        }
        std::fs::write(&file, "{}").unwrap();
        std::fs::set_permissions(&file, PermissionsExt::from_mode(0o644)).unwrap();
        assert!(read(&folder, &choices).is_err());
        std::fs::remove_dir_all(folder).unwrap();
    }
}
