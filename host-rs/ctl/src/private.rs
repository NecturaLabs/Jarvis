//! The user's own private files.

use std::{
    fs::{self, Metadata},
    io,
    os::unix::fs::MetadataExt as _,
    path::Path,
};

use jarvis_system::file;

/// More than what Jarvis saves of a login or a grant.
pub const SHORT: u64 = 1 << 20;

/// Whether a file is a regular one that belongs to the user and that no one else can read.
pub fn is_own(found: &Metadata) -> bool {
    found.is_file()
        && found.uid() == rustix::process::getuid().as_raw()
        && found.mode() & 0o077 == 0
}

/// The text of a private file, or none without the file. `None` for Python to say what is wrong
/// with it: a link, one that others can read, one that is no text, or longer than `longest`.
pub fn text(path: &Path, longest: u64) -> Option<Option<String>> {
    match fs::symlink_metadata(path) {
        Err(missing) if missing.kind() == io::ErrorKind::NotFound => return Some(None),
        found => found.ok()?,
    };
    let opened = file::written(path)?;
    let found = opened.metadata().ok()?;
    if !is_own(&found) || found.len() > longest {
        return None;
    }
    io::read_to_string(opened).ok().map(Some)
}
