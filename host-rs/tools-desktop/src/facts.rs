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
    /// What Steam starts a game by, before the game's number.
    pub game_link: String,
    /// What shows between the windows of a workspace that is not on screen.
    pub backdrop: [u8; 3],
    said: HashMap<String, HashMap<String, String>>,
}

/// Seconds end in `_s`, sizes in `_bytes`. The rest are counts and characters.
#[derive(Deserialize)]
pub struct Limits {
    answer_s: f64,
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
}

impl Limits {
    /// How long Hyprland has for each step of an answer.
    pub fn answer(&self) -> Duration {
        seconds(self.answer_s)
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
