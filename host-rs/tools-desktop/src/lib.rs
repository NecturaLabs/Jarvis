//! What Jarvis does with the desktop: its windows, and the programs that can be opened.

pub mod entries;
mod facts;
mod files;
pub mod game;
pub mod hyprland;
pub mod steam;
pub mod text;
pub mod windows;

use std::path::PathBuf;

use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

const TOOLS: [&str; 2] = ["pc_windows", "installed_programs"];

/// Where things are on this PC. Each call says it, so none here can be old.
#[derive(Default, Deserialize)]
#[serde(default)]
struct Place {
    /// Hyprland's socket, or nothing outside of it.
    socket: Option<PathBuf>,
    /// Folders of desktop entries, the user's own first.
    entries: Vec<PathBuf>,
    /// Where Steam keeps its files.
    steam: Vec<PathBuf>,
}

pub fn knows(name: &str) -> bool {
    TOOLS.contains(&name)
}

/// Does one call, and nothing when Python must. It waits for Hyprland and the disk.
pub fn call(name: &str, args: Value, setting: Value) -> Option<Value> {
    let place: Place = read(setting)?;
    match name {
        "pc_windows" => answer(windows::list(&read(args)?, place.socket.as_deref())),
        "installed_programs" => {
            let mut programs = steam::games(&place.steam);
            programs.extend(entries::installed(&place.entries));
            answer(Ok::<_, ()>(programs))
        }
        _ => None,
    }
}

fn read<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}

/// What was done, or why it was not, in words for the model.
fn answer(done: Result<impl Serialize, impl Serialize>) -> Option<Value> {
    Some(match done {
        Ok(done) => json!({"done": done}),
        Err(failed) => json!({"failed": failed}),
    })
}
