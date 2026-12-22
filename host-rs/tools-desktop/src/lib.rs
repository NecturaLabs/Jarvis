//! What Jarvis does with the desktop: its windows, the programs that can be opened, and
//! pictures of the screen.

mod caller;
pub mod entries;
mod facts;
mod failed;
mod files;
pub mod game;
mod hyprland;
pub mod picture;
mod run;
mod screenshot;
pub mod steam;
mod text;
pub mod windows;

use std::path::PathBuf;

use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

use crate::{failed::Failed, windows::Desktop};

const TOOLS: [&str; 3] = ["pc_windows", "installed_programs", "pc_screenshot"];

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

/// Does one call, and nothing when Python must, with nothing begun. It waits for Hyprland, the disk and
/// the programs that it starts, those only until `is_stopped`.
pub fn call(
    name: &str,
    args: Value,
    setting: Value,
    is_stopped: &dyn Fn() -> bool,
) -> Option<Value> {
    let place: Place = read(setting.clone())?;
    let desktop = Desktop {
        socket: place.socket.as_deref(),
    };
    match name {
        "pc_windows" => answer(windows::list(&read(args)?, &desktop)),
        "pc_screenshot" => {
            let (asked, setting) = (read(args)?, read(setting)?);
            answer(screenshot::take(&asked, &setting, &desktop, is_stopped))
        }
        "installed_programs" => {
            let mut programs = steam::games(&place.steam);
            programs.extend(entries::installed(&place.entries));
            answer(Ok(programs))
        }
        _ => None,
    }
}

fn read<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}

/// What was done, or why it was not, in words for the model.
fn answer(done: Result<impl Serialize, Failed>) -> Option<Value> {
    Some(match done {
        Ok(done) => json!({"done": done}),
        Err(failed) => json!({"failed": failed}),
    })
}
