//! What Python and Rust must agree on about the desktop, from `contracts/desktop.json`.

use std::{collections::HashMap, sync::LazyLock, time::Duration};

use jarvis_tools_web::facts::{fill, seconds};
use regex::Regex;
use serde::Deserialize;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/desktop.json"))
        .expect("contracts/desktop.json holds every fact")
});

#[derive(Deserialize)]
pub struct Facts {
    pub limits: Limits,
    /// The workspace that is out of sight.
    pub background: String,
    pub stable_id: String,
    pub address: String,
    pub games: Games,
    /// What starts a program, before its own name.
    pub launch: Vec<String>,
    /// The variable whose value tells what was started for somebody heard in what the PC plays.
    pub mark: String,
    /// What gives a web page to the user's browser, before the page's address.
    pub page_launcher: Vec<String>,
    /// Where a program opens when the user names no place.
    pub default_workspace: String,
    /// How many workspaces a user can name.
    pub workspaces: u32,
    pub power: Power,
    /// What starts the Steam client itself.
    pub steam: Vec<String>,
    /// What Steam starts a game by, before the game's number.
    pub game_link: String,
    /// What shows between the windows of a workspace that is not on screen.
    pub backdrop: [u8; 3],
    said: HashMap<String, HashMap<String, String>>,
}

/// A change of the PC's power that waits.
#[derive(Deserialize)]
pub struct Power {
    /// The name of its timer.
    pub unit: String,
    /// How long it can be called off.
    pub delay_s: u32,
}

/// Seconds end in `_s`, sizes in `_bytes`. The rest are counts and characters.
#[derive(Deserialize)]
pub struct Limits {
    answer_s: f64,
    start_s: f64,
    pub answer_bytes: u64,
    pub listed: usize,
    pub title: usize,
    pub app: usize,
    pub entries: usize,
    pub entry_bytes: u64,
    pub steam_bytes: u64,
    pub games: usize,
    pub name: usize,
    pub argument: usize,
    pub pattern: usize,
    pub capture_s: u64,
    pub copy_s: u64,
    pub pixels: u64,
    /// The most pixels of one side of a picture.
    pub side: u64,
    pub names: usize,
    open_s: f64,
    settle_s: f64,
    poll_s: f64,
    verify_s: f64,
    close_s: f64,
    look_s: f64,
    control_s: f64,
    power_s: f64,
    /// How alike a name must be to be offered, and to be taken for the one that was meant.
    pub alike: f64,
    pub sure: f64,
    pub closest: usize,
    /// How alike what the user said and a game's name must sound.
    pub sounds_like: f64,
    /// How much of what they said is compared, the newest.
    pub heard: usize,
    /// The fewest letters of a name that is told by its sound.
    pub letters: usize,
    pub site: usize,
}

impl Limits {
    /// How long Hyprland has for each step of an answer.
    pub fn answer(&self) -> Duration {
        seconds(self.answer_s)
    }

    /// How long Hyprland has to say that it started something.
    pub fn start(&self) -> Duration {
        seconds(self.start_s)
    }

    /// How long a program has to show a window.
    pub fn open(&self) -> Duration {
        seconds(self.open_s)
    }

    /// How long until its windows are looked at again: some programs replace the first one.
    pub fn settle(&self) -> Duration {
        seconds(self.settle_s)
    }

    pub fn poll(&self) -> Duration {
        seconds(self.poll_s)
    }

    /// How long a changed window has to show it.
    pub fn verify(&self) -> Duration {
        seconds(self.verify_s)
    }

    /// How long a window has to close.
    pub fn close(&self) -> Duration {
        seconds(self.close_s)
    }

    /// How long `wpctl` and `playerctl` have for one command.
    pub fn control(&self) -> Duration {
        seconds(self.control_s)
    }

    /// How long systemd has to take a power change.
    pub fn power(&self) -> Duration {
        seconds(self.power_s)
    }

    /// How long until a changed window is looked at again.
    pub fn look(&self) -> Duration {
        seconds(self.look_s)
    }
}

/// Regular expressions that tell what is a game's.
#[derive(Deserialize)]
pub struct Games {
    pub classes: String,
    pub harmless: String,
    pub runner: String,
    pub tools: String,
}

impl Limits {
    /// Whether a picture may have this size.
    pub fn holds(&self, width: u64, height: u64) -> bool {
        let pixels = width.checked_mul(height);
        width.max(height) <= self.side && pixels.is_some_and(|pixels| pixels <= self.pixels)
    }
}

/// One of the texts that Python says as well.
pub fn say(about: &str, what: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[about][what], with)
}

/// An expression of the contract that must match a whole text.
pub fn whole(pattern: &str) -> Regex {
    expression(&format!("^(?:{pattern})$"))
}

pub fn expression(pattern: &str) -> Regex {
    Regex::new(pattern).expect("contracts/desktop.json holds expressions that both sides can run")
}
