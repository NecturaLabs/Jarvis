//! What Jarvis does on the PC.

pub mod apart;
pub mod background;
pub mod boundary;
pub mod coding;
pub mod commands;
mod facts;
pub mod failed;
pub mod files;
pub mod found;
#[cfg(test)]
mod home;
mod limits;
mod log;
pub use jarvis_system::names;
mod path;
pub mod pattern;
pub mod plaintext;
mod sandbox;
pub mod search;
pub mod serious;
pub mod shell;
mod words;
mod workspace;
pub mod write;

use std::path::Path;

use jarvis_system::scope::Stop;
use serde::{Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

use crate::{failed::Failed, files::Files};

const TOOLS: [&str; 5] = [
    "list_dir",
    "read_file",
    "search_files",
    "bind_file",
    "write_file",
];

pub fn knows(name: &str) -> bool {
    TOOLS.contains(&name)
}

/// Does one call, and nothing when Python must. It waits for the disk. `program` is this one, which
/// runs [`apart::run`] for the command [`apart::COMMAND`].
pub fn call(name: &str, args: Value, setting: Value, program: &Path, stop: &Stop) -> Option<Value> {
    let files: Files = read(setting)?;
    match name {
        "list_dir" => answer(files.list(&read(args)?, stop).map(Some)),
        "read_file" => answer(files.read(&read(args)?)),
        "search_files" => answer(files.search(&read(args)?, program, stop).map(Some)),
        "bind_file" => answer(files.bind(&read(args)?)),
        "write_file" => answer(files.write(&read(args)?).map(Some)),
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
