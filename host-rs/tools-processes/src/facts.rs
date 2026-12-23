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
}

/// One of the texts that Python says as well.
pub fn say(about: &str, what: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[about][what], with)
}
