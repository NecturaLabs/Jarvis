//! What Jarvis does on the PC.

pub mod apart;
pub mod boundary;
mod facts;
pub mod failed;
pub mod files;
pub mod found;
#[cfg(test)]
mod home;
mod log;
pub mod names;
mod path;
pub mod pattern;
mod plaintext;
pub mod search;
pub mod serious;
mod words;

use std::path::Path;

use jarvis_system::scope::Stop;
use serde::{Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

use crate::{failed::Failed, files::Files};

const TOOLS: [&str; 3] = ["list_dir", "read_file", "search_files"];

pub fn knows(name: &str) -> bool {
    TOOLS.contains(&name)
}

/// Does one call, and nothing when Python must. It waits for the disk. `program` is this one, which
/// runs [`apart::run`] for the command [`apart::COMMAND`].
pub fn call(name: &str, args: Value, setting: Value, program: &Path, stop: &Stop) -> Option<Value> {
    let files: Files = read(setting)?;
    match name {
        "list_dir" => answer(files.list(&read(args)?).map(Some)),
        "read_file" => answer(files.read(&read(args)?)),
        "search_files" => answer(files.search(&read(args)?, program, stop).map(Some)),
        _ => None,
    }
}

fn read<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}

fn answer(done: Result<Option<impl Serialize>, Failed>) -> Option<Value> {
    match done {
        Ok(done) => done.map(|done| json!({"done": done})),
        Err(failed) => Some(json!({"failed": failed})),
    }
}
