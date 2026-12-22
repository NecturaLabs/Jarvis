//! Jarvis's own folder among the user's files (ADR 0025): makes it and says why it cannot be used.
//!
//! What a tool writes there is safe only while nobody else can put another folder in its place.

use std::{
    fs::{self, DirBuilder, Metadata},
    io::{self, ErrorKind},
    os::unix::fs::{DirBuilderExt as _, MetadataExt as _},
    path::Path,
};

use jarvis_settings::folders::{pure, real};
use rustix::process::geteuid;
use serde_json::{Map, Value};

use crate::{contract::of_workspace, python::reason};

/// Others may write to a folder.
const OPEN: u32 = 0o022;
/// Nobody may rename in a folder what is not theirs.
const STICKY: u32 = 0o1000;

/// The folder the settings name.
pub fn folder(values: &Map<String, Value>, home: &Path) -> String {
    let named = values["files"]["workspace"].as_str().unwrap_or_default();
    match named.strip_prefix('~') {
        Some(rest) => pure(&format!("{}{rest}", home.display())),
        None => pure(named),
    }
}

/// Makes the folder if there is none, and says why it cannot be used. One that is there is never
/// changed.
pub fn trouble(folder: &Path) -> Option<String> {
    match fs::symlink_metadata(folder) {
        Ok(found) => of_folder(&found).or_else(|| of_those_above(folder)),
        Err(error) if error.kind() == ErrorKind::NotFound => match made(folder) {
            Ok(found) => of_folder(&found).or_else(|| of_those_above(folder)),
            Err(error) => Some(of_workspace("unmade", &[("why", &reason(&error))])),
        },
        Err(error) => Some(of_workspace("unread_why", &[("why", &reason(&error))])),
    }
}

fn made(folder: &Path) -> io::Result<Metadata> {
    if let Some(above) = folder.parent() {
        fs::create_dir_all(above)?;
    }
    match DirBuilder::new().mode(0o700).create(folder) {
        Err(error) if error.kind() == ErrorKind::AlreadyExists && folder.is_dir() => {}
        made => made?,
    }
    fs::symlink_metadata(folder)
}

/// Why a folder is not the user's alone.
fn of_folder(found: &Metadata) -> Option<String> {
    let why = if found.is_symlink() {
        "link"
    } else if !found.is_dir() {
        "not_folder"
    } else if found.uid() != geteuid().as_raw() {
        "other_owner"
    } else if found.mode() & OPEN != 0 {
        "others_write"
    } else {
        return None;
    };
    Some(of_workspace(why, &[]))
}

/// Whether somebody else could move the folder away and put another in its place.
fn of_those_above(folder: &Path) -> Option<String> {
    let folder = real(folder);
    folder.ancestors().skip(1).find_map(|above| {
        let found = fs::symlink_metadata(above).ok()?;
        let why = if ![0, geteuid().as_raw()].contains(&found.uid()) {
            "above_owner"
        } else if found.mode() & OPEN != 0 && found.mode() & STICKY == 0 {
            "above_write"
        } else {
            return None;
        };
        let folder = above.display().to_string();
        Some(of_workspace(why, &[("folder", &folder)]))
    })
}
