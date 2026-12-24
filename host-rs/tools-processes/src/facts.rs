//! What Python and Rust must agree on about processes, from `contracts/processes.json`.

use std::{collections::HashMap, sync::LazyLock};

use jarvis_tools_web::facts::fill;
use serde::Deserialize;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/processes.json"))
        .expect("contracts/processes.json holds every fact")
});

#[derive(Deserialize)]
pub struct Facts {
    pub limits: Limits,
    /// Words of a spoken name that name no program.
    pub filler: Vec<String>,
    pub protected: Protected,
    pub stats: Stats,
    pub watch: Watch,
    said: HashMap<String, HashMap<String, String>>,
}

/// Seconds end in `_s`. The rest are counts and characters.
#[derive(Deserialize)]
pub struct Limits {
    pub shown: usize,
    pub listed: usize,
    pub protected_shown: usize,
    pub spoken_least: usize,
    pub title: usize,
    pub program: usize,
    /// The kernel cuts a command name to this many characters.
    pub command: usize,
    pub sample_s: f64,
    /// How long a process that was told to end is waited for.
    pub stop_wait_s: f64,
    /// Of the name of a game that another program is not stopped for.
    pub game: usize,
}

/// What a report of the whole PC goes by.
#[derive(Deserialize)]
pub struct Stats {
    pub cpu_sample_s: f64,
    /// How long the figures are waited for.
    pub within_s: f64,
    /// How many programs are named, and from which share of the processor one is busy.
    pub top: usize,
    pub busy_percent: f64,
    /// From which temperature a part is hot, in degrees Celsius, and from which share memory or a disk is
    /// nearly full.
    pub hot_c: f64,
    pub nearly_full: f64,
    /// How many characters of a part's name are shown.
    pub hardware: usize,
    /// Units as they are shown, and in words.
    pub in_words: Vec<(String, String)>,
}

/// What a look of a watch goes by.
#[derive(Deserialize)]
pub struct Watch {
    /// How long each part of a look is waited for.
    pub process_s: f64,
    pub windows_s: f64,
    pub picture_s: f64,
    /// How long a process waits for a disk, and at how many looks, until it is stuck.
    pub stuck_s: f64,
    pub stuck_checks: u32,
    /// How often a picture must have changed before it can freeze, and at how many looks it is the same then.
    pub freeze_changes: u32,
    pub freeze_checks: u32,
    /// How long it is the same while its process does less than `freeze_cpu` of one processor, or whatever it
    /// does.
    pub freeze_s: f64,
    pub freeze_cpu: f64,
    pub freeze_long_s: f64,
}

/// What is never stopped, each with why.
#[derive(Deserialize)]
pub struct Protected {
    pub programs: Vec<(String, String)>,
    /// By how a name begins.
    pub beginnings: Vec<(String, String)>,
    pub units: Vec<(String, String)>,
    pub rules: Rules,
}

/// Processes that are protected for what they are, whatever their name.
#[derive(Deserialize)]
pub struct Rules {
    pub init: String,
    pub kernel: String,
    pub other_user: String,
    pub jarvis: String,
    pub session: String,
    pub login_shell: String,
    pub session_scope: String,
    pub foreign_parent: String,
    pub unread: String,
}

/// One of the texts that Python says as well.
pub fn say(about: &str, what: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[about][what], with)
}
