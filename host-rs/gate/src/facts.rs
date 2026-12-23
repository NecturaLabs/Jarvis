//! What Python and Rust must agree on, from `contracts/gate.json`.

use std::{
    collections::{BTreeMap, HashMap},
    sync::LazyLock,
};

use serde::Deserialize;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/gate.json"))
        .expect("contracts/gate.json holds every fact")
});

#[derive(Deserialize)]
pub struct Facts {
    pub tools: Tools,
    pub compared: Compared,
    pub origins: Origins,
    reasons: HashMap<String, String>,
    pub refused: HashMap<String, Said>,
    pub sources: HashMap<String, String>,
    pub owner: Owner,
}

/// The tools a rule is about, by name.
#[derive(Deserialize)]
pub struct Tools {
    pub heard_never_changes: Vec<String>,
    pub heard_reads_bare: Vec<String>,
    pub by_effect: Vec<String>,
    pub sandbox_never: Vec<String>,
    pub sandbox_caller_reads: Vec<String>,
    pub sandbox_playback: Vec<String>,
    /// The argument in which a tool types words into a page.
    pub typing: HashMap<String, String>,
    /// What is kept of such words until the page was asked, and the argument that says it was.
    pub typed: String,
    pub asked: String,
}

#[derive(Deserialize)]
pub struct Compared {
    pub quotes: BTreeMap<char, char>,
}

#[derive(Deserialize)]
pub struct Origins {
    pub remembered: Vec<String>,
}

#[derive(Deserialize)]
pub struct Said {
    pub text: String,
    #[serde(default)]
    pub spoken: String,
}

#[derive(Deserialize)]
pub struct Owner {
    pub only: String,
    pub why: Why,
    pub step: Step,
    pub read: HashMap<String, String>,
    pub earlier: String,
}

#[derive(Deserialize)]
pub struct Why {
    pub heard: String,
    pub overlap: String,
    pub outside: String,
    pub scheduled: String,
}

#[derive(Deserialize)]
pub struct Step {
    pub ask: String,
    pub heard: String,
    pub overlap: String,
    pub outside: String,
    pub remembered: String,
}

/// Why a call was refused, as the audit log keeps it.
pub fn reason(name: &str) -> &'static str {
    &FACTS.reasons[name]
}

/// Whether a list of the contracts names a tool.
pub fn lists(tools: &[String], name: &str) -> bool {
    tools.iter().any(|tool| tool == name)
}
