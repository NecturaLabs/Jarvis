//! The record of what an install made, which is all that `jarvisctl uninstall` removes (ADR 0019).

use std::{
    fs, io,
    path::{Path, PathBuf},
};

use jarvis_program::pyjson;
use jarvis_settings::folders::{pure, real};
use serde_json::{Map, Value, json};

use crate::{Refused, contract::refused, files, place::Place, python::trouble};

const VERSION: u64 = 1;

/// What an install made.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Record {
    /// The names of its units.
    pub units: Vec<String>,
    /// The Python environment the installer made.
    pub venv: Option<String>,
    /// The link to `jarvisctl` among the user's programs.
    pub link: Option<String>,
    /// The folders for models that were not there before.
    pub folders: Vec<String>,
}

pub fn file(place: &Place) -> String {
    format!("{}/installed.json", place.state)
}

/// Where the installer puts the command, among the user's programs.
pub fn link_file(place: &Place) -> String {
    format!("{}/.local/bin/jarvisctl", place.folders.home.display())
}

/// A path with the links on the way to it followed, but not one at its own name. A checkout reached
/// through a linked folder has two paths, and this is the same for both.
pub fn real_place(path: &Path) -> PathBuf {
    match (path.parent(), path.file_name()) {
        (Some(above), Some(name)) => real(above).join(name),
        _ => real(path),
    }
}

/// Where the link at `path` leads, as such a place. `None` when it is no link.
pub fn target(path: &Path) -> Option<PathBuf> {
    let target = fs::read_link(path).ok()?;
    Some(real_place(&path.parent()?.join(target)))
}

/// Reads the record. `None` when there is none, as in an install from before it.
///
/// # Errors
///
/// It is not the user's own private file, or not what this version writes.
pub fn read(place: &Place) -> Result<Option<Record>, Refused> {
    let path = file(place);
    let text = files::read_private(&path)
        .map_err(|error| refused("record_unread", &[("why", &trouble(&error, &path))]))?;
    let Some(text) = text else {
        return Ok(None);
    };
    let held: Value = serde_json::from_str(&text).map_err(|error| {
        let about = [("path", path.as_str()), ("why", &error.to_string())];
        refused("record_no_json", &about)
    })?;
    let held = held.as_object().cloned().unwrap_or_default();
    if held.get("version").and_then(Value::as_u64) != Some(VERSION) {
        let about = [("path", path.as_str()), ("version", &VERSION.to_string())];
        return Err(refused("record_version", &about));
    }
    let whole = |value: &str, key: &str| match value {
        "" => Ok(None),
        value if value.starts_with('/') => Ok(Some(pure(value))),
        _ => Err(refused("record_path", &[("path", &path), ("key", key)])),
    };
    let one = |key: &str| match held.get(key) {
        None | Some(Value::Null) => Ok(None),
        Some(value) => whole(value.as_str().unwrap_or("no path"), key),
    };
    let folders = names(&held, "folders", &path)?;
    let folders: Result<Vec<_>, _> = folders.iter().map(|one| whole(one, "folders")).collect();
    Ok(Some(Record {
        units: names(&held, "units", &path)?,
        venv: one("venv")?,
        link: one("link")?,
        folders: folders?.into_iter().flatten().collect(),
    }))
}

fn names(held: &Map<String, Value>, key: &str, path: &str) -> Result<Vec<String>, Refused> {
    let Some(value) = held.get(key) else {
        return Ok(Vec::new());
    };
    let names = value.as_array().and_then(|all| {
        let name = |one: &Value| one.as_str().map(str::to_owned);
        all.iter().map(name).collect::<Option<Vec<_>>>()
    });
    names.ok_or_else(|| refused("record_names", &[("path", path), ("key", key)]))
}

/// Adds what was made to the record. One that cannot be read is replaced, for it can no longer say
/// what it held.
///
/// # Errors
///
/// It cannot be written.
pub fn add(place: &Place, made: Record) -> io::Result<()> {
    let known = read(place).ok().flatten();
    let old = known.clone().unwrap_or_default();
    let new = Record {
        units: joined(old.units, made.units),
        venv: made.venv.or(old.venv),
        link: made.link.or(old.link),
        folders: joined(old.folders, made.folders),
    };
    if known.is_none_or(|known| known != new) {
        write(place, &new)?;
    }
    Ok(())
}

fn joined(mut old: Vec<String>, new: Vec<String>) -> Vec<String> {
    for one in new {
        if !old.contains(&one) {
            old.push(one);
        }
    }
    old
}

/// Takes a unit that Jarvis itself removed out of the record.
///
/// # Errors
///
/// It cannot be written.
pub fn drop_unit(place: &Place, unit: &str) -> io::Result<()> {
    match read(place) {
        Ok(Some(mut record)) if record.units.iter().any(|one| one == unit) => {
            record.units.retain(|one| one != unit);
            write(place, &record)
        }
        _ => Ok(()),
    }
}

fn write(place: &Place, record: &Record) -> io::Result<()> {
    let held = json!({
        "folders": record.folders,
        "link": record.link.as_deref().unwrap_or_default(),
        "units": record.units,
        "venv": record.venv.as_deref().unwrap_or_default(),
        "version": VERSION,
    });
    files::write_private(&file(place), &pyjson::indented(&held))
}
