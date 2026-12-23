//! Why Jarvis's own folder cannot be used, in the words Python has too.

use std::{fs::Metadata, io, path::Path};

use jarvis_system::workspace::{Fault, fault, of_folder};

use crate::{facts::say, log, names::text, path::real};

/// Why the folder that the user named cannot be used, or nothing when it can. With `create` a missing
/// one is made.
pub fn problem(folder: &Path, create: bool) -> Option<String> {
    fault(folder, create, real).map(|fault| worded(&fault))
}

/// Why a folder is not the user's alone.
pub fn problem_with(found: &Metadata) -> Option<String> {
    of_folder(found).map(|fault| worded(&fault))
}

fn worded(fault: &Fault) -> String {
    let with = |name, value: &str| say("workspace", fault.name(), &[(name, value)]);
    match fault {
        Fault::Unread(error) | Fault::Unmade(error) => {
            log::failed("workspace", format!("{:?}", error.kind()));
            with("why", &reason(error))
        }
        Fault::AboveOwner(folder) | Fault::AboveWrite(folder) => {
            with("folder", &text(folder.as_os_str()))
        }
        _ => say("workspace", fault.name(), &[]),
    }
}

/// As `strerror` says it, without the number that Rust adds.
fn reason(error: &io::Error) -> String {
    let words = error
        .raw_os_error()
        .map(rustix::io::Errno::from_raw_os_error);
    let words = words.map_or_else(|| error.to_string(), |error| error.to_string());
    let words = words.split(" (os error").next().unwrap_or_default();
    words.to_owned()
}
