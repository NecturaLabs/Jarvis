//! The reports, plans, notes and code that Jarvis saves under `artifacts/` in the workspace.
//!
//! The model gives what a report is made from, and `jarvis-reports` writes its page. The model may only
//! change what it was shown whole. The caller knows what that was and says it with each call, as nothing
//! is kept here between two.

mod changes;
mod failed;
mod files;
mod shown;

use std::path::PathBuf;

use jarvis_contracts::artifacts::kind;
use jarvis_system::{scope::Stop, until::Until};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Map, Value, json};

pub use changes::{new_path, stamp};

use crate::{
    changes::{Asked, words},
    failed::{Failed, say},
    files::Files,
    shown::Known,
};

const TOOLS: [&str; 6] = [
    "artifact_made",
    "artifact_changed",
    "artifact_create",
    "artifact_update",
    "artifact_list",
    "artifact_delete",
];

/// Each call says it, so none here can be old.
#[derive(Deserialize)]
struct Setting {
    workspace: PathBuf,
    /// Characters of a result that reach the model.
    room: usize,
    /// What the model was shown of the file that the call names.
    #[serde(default)]
    known: Value,
    /// Until when a file may be changed. Without it, it is too late.
    #[serde(default)]
    until: Until,
}

pub fn knows(name: &str) -> bool {
    TOOLS.contains(&name)
}

/// Does one call, and nothing when Python must. It waits for the disk.
pub fn call(name: &str, args: Value, setting: Value, stop: &Stop) -> Option<Value> {
    let Setting {
        workspace,
        room,
        known,
        until,
    } = read(setting)?;
    let args: Map<String, Value> = read(args)?;
    let files = Files {
        workspace,
        until,
        stop,
    };
    // One of another form says nothing, and then nothing was shown.
    let known: Known = read(known).unwrap_or_default();
    let done = match name {
        "artifact_made" => changes::made(&args),
        "artifact_changed" => changes::changed(&files, &args, &known, room),
        "artifact_create" => files.create(&args),
        "artifact_update" => files.update(&args),
        "artifact_list" if args.contains_key("path") => shown::one(&files, &args, room),
        "artifact_list" => files.listed(words(&args, "category")),
        "artifact_delete" => files.delete(words(&args, "path")),
        _ => return None,
    };
    Some(match done {
        Ok(done) => json!({"done": done}),
        Err(failed) => json!({"failed": failed}),
    })
}

fn read<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}

/// Whether a file is one that `jarvis-reports` writes, by its name.
fn is_page(path: &str) -> bool {
    kind(path) == "html"
}

/// The text of a file that holds no report.
fn content(args: &Asked) -> Result<&str, Failed> {
    use jarvis_contracts::artifacts::LARGEST;
    let content = words(args, "content");
    if content.contains('\0') {
        return Err(Failed::new(say("nulls", &[])));
    }
    if content.len() > LARGEST {
        let limit = (LARGEST / 1024).to_string();
        return Err(Failed::new(say("size", &[("limit", &limit)])));
    }
    Ok(content)
}
