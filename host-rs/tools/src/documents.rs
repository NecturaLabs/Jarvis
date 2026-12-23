//! The document tools of a request in Jarvis Web, with the crate the terminal client has too.
//!
//! Who asks, what may be written where and what the model gave is checked by the caller. The crate opens
//! the files by itself and follows no link, so a folder that is changed meanwhile leads nowhere else.

use std::path::PathBuf;

use jarvis_documents::{MADE, available, execute_here};
use jarvis_system::{scope::Stop, until::Until};
use serde::Deserialize;
use serde_json::{Value, json};

/// Each call says it, so none here can be old.
#[derive(Deserialize)]
struct Setting {
    workspace: PathBuf,
    /// Until when a file may be made. Without it, it is too late.
    #[serde(default)]
    until: Until,
}

/// A folder in a workspace is only for who it belongs to.
const FOLDERS: u32 = 0o700;

pub fn knows(name: &str) -> bool {
    matches!(
        name,
        "create_document" | "edit_document" | "redact_docx" | "redact_xlsx" | "redact_pdf"
    )
}

/// Make one document, and nothing when Python must. `failed` says that no file was made.
pub fn call(name: &str, args: &Value, setting: Value, stop: &Stop) -> Value {
    let Ok(Setting { workspace, until }) = serde_json::from_value(setting) else {
        return Value::Null;
    };
    if !available(name) {
        return Value::Null;
    }
    let over = || stop.is_set() || until.is_over();
    let made = execute_here(&workspace, name, args, &over, FOLDERS, &mut || !over());
    let text = made["text"].as_str().unwrap_or_default();
    if made["ok"] == true {
        json!({"done": text.strip_prefix(MADE).unwrap_or(text)})
    } else {
        json!({"failed": made["reason"]})
    }
}
