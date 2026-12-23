//! Jarvis's own folder among the user's files (ADR 0025): makes it and says why it cannot be used.

use std::path::Path;

use jarvis_settings::folders::{pure, real};
use jarvis_system::workspace::{Fault, fault};
use serde_json::{Map, Value};

use crate::{contract::of_workspace, python::reason};

/// The folder the settings name.
pub fn folder(values: &Map<String, Value>, home: &Path) -> String {
    let named = values["files"]["workspace"].as_str().unwrap_or_default();
    match named.strip_prefix('~') {
        Some(rest) => pure(&format!("{}{rest}", home.display())),
        None => pure(named),
    }
}

/// Says why the folder cannot be used. With `create` one that is missing is made. One that is there
/// is never changed.
pub fn trouble(folder: &Path, create: bool) -> Option<String> {
    let fault = fault(folder, create, real)?;
    let with = |name, value: String| of_workspace(fault.name(), &[(name, &value)]);
    Some(match &fault {
        Fault::Unread(error) | Fault::Unmade(error) => with("why", reason(error)),
        Fault::AboveOwner(folder) | Fault::AboveWrite(folder) => {
            with("folder", folder.display().to_string())
        }
        _ => of_workspace(fault.name(), &[]),
    })
}
