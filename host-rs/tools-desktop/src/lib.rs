//! What Jarvis does with the desktop: its windows, the programs that can be opened, web pages for the
//! browser, and pictures of the screen.

mod caller;
mod change;
pub mod entries;
mod facts;
mod failed;
mod files;
pub mod game;
mod going;
pub mod hyprland;
mod names;
mod open;
mod page;
pub mod picture;
mod run;
mod screenshot;
mod shell;
pub mod steam;
pub mod text;
pub mod windows;

use std::path::PathBuf;

use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

use crate::{entries::Programs, failed::Failed, going::Going, windows::Desktop};

const TOOLS: [&str; 10] = [
    "pc_windows",
    "installed_programs",
    "pc_screenshot",
    "check_app",
    "open_app",
    "open_url",
    "check_window",
    "pc_window",
    "check_close",
    "pc_window_close",
];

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
/// the programs that it starts, for those only until `is_stopped`.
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
    let installed = || {
        let mut programs = steam::games(&place.steam);
        programs.extend(entries::installed(&place.entries));
        programs
    };
    match name {
        "pc_windows" => answer(windows::list(&read(args)?, &desktop)),
        "pc_screenshot" => {
            let setting: screenshot::Setting = read(setting)?;
            let going = Going::new(setting.until, is_stopped);
            answer(screenshot::take(&read(args)?, &setting, &desktop, &going))
        }
        "installed_programs" => answer(Ok(installed())),
        "check_app" => answer(open::check(&read(args)?, &read(setting)?, &installed)),
        "open_app" => {
            let (asked, setting): (_, open::Setting) = (read(args)?, read(setting)?);
            let going = Going::new(setting.until, is_stopped);
            let entries = &place.entries;
            answer(open::open(
                &asked, &setting, &installed, entries, &desktop, &going,
            )?)
        }
        "open_url" => {
            let setting: page::Setting = read(setting)?;
            let going = Going::new(setting.until, is_stopped);
            answer(page::open(
                &read(args)?,
                &setting,
                &place.entries,
                &desktop,
                &going,
            ))
        }
        "check_window" => {
            let programs = Programs::new(&place.entries);
            let (asked, setting) = (read(args)?, read(setting)?);
            answer(change::check(&asked, &setting, &programs, &desktop))
        }
        "pc_window" => {
            let programs = Programs::new(&place.entries);
            let (asked, setting): (_, change::Setting) = (read(args)?, read(setting)?);
            let going = Going::new(setting.until, is_stopped);
            answer(change::change(
                &asked, &setting, &programs, &desktop, &going,
            ))
        }
        "check_close" => {
            let programs = Programs::new(&place.entries);
            let (asked, setting) = (read(args)?, read(setting)?);
            answer(change::check_close(&asked, &setting, &programs, &desktop))
        }
        "pc_window_close" => {
            let programs = Programs::new(&place.entries);
            let (asked, setting): (_, change::Setting) = (read(args)?, read(setting)?);
            let going = Going::new(setting.until, is_stopped);
            answer(change::close(&asked, &setting, &programs, &desktop, &going))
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
