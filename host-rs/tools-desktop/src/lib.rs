//! What Jarvis does with the desktop: its windows, the programs that can be opened, web pages for the
//! browser, and pictures of the screen.

mod caller;
mod change;
mod control;
pub mod entries;
mod facts;
mod failed;
mod files;
pub mod game;
mod going;
pub mod hyprland;
mod names;
mod open;
pub mod page;
pub mod picture;
pub mod players;
mod power;
mod run;
pub mod screenshot;
mod shell;
pub mod steam;
pub mod text;
mod volume;
pub mod windows;

use std::{collections::BTreeMap, path::PathBuf};

use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

use jarvis_system::until::Until;

use crate::{
    entries::{Program, Programs},
    failed::Failed,
    going::Going,
    players::Players,
    run::Environment,
    volume::Volume,
    windows::Desktop,
};

const TOOLS: [&str; 15] = [
    "pc_windows",
    "pc_screenshot",
    "check_app",
    "open_app",
    "open_url",
    "check_window",
    "pc_window",
    "check_close",
    "pc_window_close",
    "check_volume",
    "pc_volume",
    "check_media",
    "pc_media",
    "check_power",
    "pc_power",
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

/// Does one call, or nothing when it does not understand it. It waits for Hyprland, the disk and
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
    let installed = || installed(&place.entries, &place.steam);
    match name {
        "pc_windows" => answer(windows::list(&read(args)?, &desktop)),
        "pc_screenshot" => {
            let setting: screenshot::Setting = read(setting)?;
            let going = Going::new(setting.until, is_stopped);
            answer(screenshot::take(&read(args)?, &setting, &desktop, &going))
        }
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
        "check_volume" | "pc_volume" | "check_media" | "pc_media" => {
            let setting: Control = read(setting)?;
            sound(name, args, &setting, is_stopped)
        }
        "check_power" | "pc_power" => {
            let setting: power::Setting = read(setting)?;
            let going = Going::new(setting.until, is_stopped);
            let (power, asked) = (setting.at(&going), read(args)?);
            if name == "pc_power" {
                answer(power.call(&asked))
            } else {
                answer(power.check(&asked))
            }
        }
        _ => None,
    }
}

/// The programs that are installed: those of desktop entries, then Steam's games. An entry wins over a
/// game of the same name: it is the shortcut the user made for it.
pub fn installed(entries: &[PathBuf], steam: &[PathBuf]) -> BTreeMap<String, Program> {
    let mut programs = steam::games(steam);
    programs.extend(entries::installed(entries));
    programs
}

/// How `wpctl` and `playerctl` are run.
#[derive(Deserialize)]
struct Control {
    environment: Environment,
    #[serde(default)]
    until: Until,
}

fn sound(
    name: &str,
    args: Value,
    setting: &Control,
    is_stopped: &dyn Fn() -> bool,
) -> Option<Value> {
    let going = &Going::new(setting.until, is_stopped);
    let environment = &setting.environment;
    let volume = Volume { environment, going };
    let players = Players { environment, going };
    match name {
        "check_volume" => answer(volume.check(&read(args)?)),
        "pc_volume" => answer(volume.call(&read(args)?)),
        "check_media" => answer(players.check(&read(args)?)),
        "pc_media" => answer(players.call(&read(args)?)),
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
