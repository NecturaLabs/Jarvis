//! Whether Jarvis's own folder is safe to write in: the user's alone, so that nobody else can put
//! another in its place. One that is missing is made. One that is there is never changed to fit.

use std::{
    fs::{self, DirBuilder, Metadata},
    io,
    os::unix::fs::{DirBuilderExt as _, MetadataExt as _},
    path::Path,
};

use rustix::process::geteuid;

use crate::{facts::say, log, names::text, path::real};

const OTHERS_WRITE: u32 = 0o022;
/// On a folder where only the owner of a file may rename it.
const STICKY: u32 = 0o1000;

fn why(what: &str) -> String {
    say("workspace", what, &[])
}

fn failed(what: &str, error: &io::Error) -> String {
    log::failed("workspace", format!("{:?}", error.kind()));
    let words = error
        .raw_os_error()
        .map(rustix::io::Errno::from_raw_os_error);
    // As `strerror` says it, without the number that Rust adds.
    let words = words.map_or_else(|| error.to_string(), |error| error.to_string());
    let words = words.split(" (os error").next().unwrap_or_default();
    say("workspace", what, &[("why", words)])
}

/// Why the folder that the user named cannot be used, or nothing when it can. A link at its own name
/// is refused, one further up is not. With `create` a missing one is made.
pub fn problem(folder: &Path, create: bool) -> Option<String> {
    match fs::symlink_metadata(folder) {
        Ok(found) => problem_with(&found).or_else(|| above(folder)),
        Err(error) if error.kind() != io::ErrorKind::NotFound => Some(failed("unread_why", &error)),
        Err(_) if create => match make(folder) {
            Ok(found) => problem_with(&found).or_else(|| above(folder)),
            Err(error) => Some(failed("unmade", &error)),
        },
        Err(_) => above(folder),
    }
}

fn make(folder: &Path) -> io::Result<Metadata> {
    if let Some(above) = folder.parent() {
        fs::create_dir_all(above)?;
    }
    match DirBuilder::new().mode(0o700).create(folder) {
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
        made => made?,
    }
    fs::symlink_metadata(folder)
}

/// Why a folder is not the user's alone.
pub fn problem_with(found: &Metadata) -> Option<String> {
    let what = if found.is_symlink() {
        "link"
    } else if !found.is_dir() {
        "not_folder"
    } else if found.uid() != geteuid().as_raw() {
        "other_owner"
    } else if found.mode() & OTHERS_WRITE != 0 {
        "others_write"
    } else {
        return None;
    };
    Some(why(what))
}

/// Why a folder further up lets someone else move this one away.
fn above(folder: &Path) -> Option<String> {
    real(folder).ancestors().skip(1).find_map(|folder| {
        let found = fs::symlink_metadata(folder).ok()?;
        let what = if found.uid() != 0 && found.uid() != geteuid().as_raw() {
            "above_owner"
        } else if found.mode() & OTHERS_WRITE != 0 && found.mode() & STICKY == 0 {
            "above_write"
        } else {
            return None;
        };
        Some(say(
            "workspace",
            what,
            &[("folder", &text(folder.as_os_str()))],
        ))
    })
}
