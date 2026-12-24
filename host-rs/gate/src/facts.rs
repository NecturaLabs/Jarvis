//! What Python and Rust must agree on, from `contracts/gate.json`.

use std::{
    collections::{BTreeMap, HashMap},
    sync::LazyLock,
};

use serde::Deserialize;
use serde_json::Value;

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
    pub web: Web,
}

/// A change that may follow a look at what it changes.
#[derive(Deserialize)]
pub struct SmallStep {
    /// Where the text of the look comes from.
    pub look: String,
    /// The argument that says how far it goes, and how far it may.
    pub number: String,
    pub most: u64,
}

/// The tools a rule is about, by name.
#[derive(Deserialize)]
pub struct Tools {
    pub heard_never_changes: Vec<String>,
    pub heard_reads_bare: Vec<String>,
    pub by_effect: Vec<String>,
    /// Those of them that may follow a look at what they change, and where the text of that is from.
    pub after_a_look: HashMap<String, SmallStep>,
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

/// What a web chat's request may change, by the user's words.
#[derive(Deserialize)]
pub struct Web {
    /// What the model reads before the user's words when it is asked what they allow.
    pub prompt: Vec<String>,
    pub tool: Value,
    pub tokens: u32,
    pub argument_characters: usize,
    pub rounds: usize,
    pub asked: usize,
    pub earlier_characters: usize,
    pub answer_s: f64,
    /// What the user can rule out.
    pub limits: Vec<String>,
    /// What holds from one check to the next when that one does not finish.
    pub kept: Vec<String>,
    /// The labels that let something change.
    pub changes: Vec<String>,
    pub documents: Vec<String>,
    pub refused: HashMap<String, String>,
    pub one_folder: String,
}

/// Why a call was refused, as the audit log keeps it.
pub fn reason(name: &str) -> &'static str {
    &FACTS.reasons[name]
}

/// Whether a list of the contracts names a tool.
pub fn lists(tools: &[String], name: &str) -> bool {
    tools.iter().any(|tool| tool == name)
}
