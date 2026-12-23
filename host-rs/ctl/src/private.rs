//! The user's own private files.

use std::{fs, io, os::unix::fs::MetadataExt as _, path::Path};

use jarvis_system::file;

/// More than any of them holds.
const LONGEST: u64 = 1 << 20;

/// The text of a private file, or none without the file. `None` for Python to say what is wrong
/// with it: a link, one that others can read, one that is no text.
pub fn text(path: &Path) -> Option<Option<String>> {
    match fs::symlink_metadata(path) {
        Err(missing) if missing.kind() == io::ErrorKind::NotFound => return Some(None),
        found => found.ok()?,
    };
    let opened = file::written(path)?;
    let found = opened.metadata().ok()?;
    let mine = found.uid() == rustix::process::getuid().as_raw() && found.mode() & 0o077 == 0;
    if !mine || found.len() > LONGEST {
        return None;
    }
    io::read_to_string(opened).ok().map(Some)
}
