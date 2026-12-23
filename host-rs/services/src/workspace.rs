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

/// Makes the folder if there is none, and says why it cannot be used. One that is there is never
/// changed.
pub fn trouble(folder: &Path) -> Option<String> {
    fault(folder, true, real).map(|fault| said(&fault))
}

/// Why the folder cannot be used, without making one that is missing.
pub fn problem(folder: &Path) -> Option<String> {
    fault(folder, false, real).map(|fault| said(&fault))
}

fn said(fault: &Fault) -> String {
    let with = |name, value: String| of_workspace(fault.name(), &[(name, &value)]);
    match fault {
        Fault::Unread(error) | Fault::Unmade(error) => with("why", reason(error)),
        Fault::AboveOwner(folder) | Fault::AboveWrite(folder) => {
            with("folder", folder.display().to_string())
        }
        _ => of_workspace(fault.name(), &[]),
    }
}
