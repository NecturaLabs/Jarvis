//! The user's own private files.

use std::{
    fs::{self, Metadata},
    io::ErrorKind,
    os::unix::fs::MetadataExt as _,
    path::Path,
};

use jarvis_services::trouble;
use jarvis_system::file;

use crate::line::{LINE, filled};

/// More than what Jarvis saves of a login or a grant.
pub const SHORT: u64 = 1 << 20;

/// Whether a file is a regular one that belongs to the user and that no one else can read.
pub fn is_own(found: &Metadata) -> bool {
    found.is_file()
        && found.uid() == rustix::process::getuid().as_raw()
        && found.mode() & 0o077 == 0
}

/// What is wrong with a file that is none.
pub fn not_own(path: &Path) -> String {
    filled(
        &LINE.archive.said["not_own"],
        &[("path", &path.to_string_lossy())],
    )
}

/// The text of a private file, or none without the file. `None` for one that Jarvis does not use: a
/// link, one that others can read, one that is no text, or longer than `longest`.
pub fn text(path: &Path, longest: u64) -> Option<Option<String>> {
    read(path, longest).ok()
}

/// The same, with what is wrong with the file.
pub fn read(path: &Path, longest: u64) -> Result<Option<String>, String> {
    file::read_private_within(path, longest).map_err(|why| {
        // One that cannot even be looked at is in a folder that is shut.
        if let Err(why) = fs::symlink_metadata(path) {
            return trouble(&why, &path.to_string_lossy());
        }
        match why.kind() {
            ErrorKind::PermissionDenied | ErrorKind::FileTooLarge => not_own(path),
            _ => trouble(&why, &path.to_string_lossy()),
        }
    })
}
