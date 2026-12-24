//! What the search says and its limits, from `contracts/session_search.json`.

use std::{collections::HashMap, sync::LazyLock};

use jarvis_tools_web::{
    facts::fill,
    text::{is_printable, one_line},
};
use serde::Deserialize;

static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/session_search.json"))
        .expect("contracts/session_search.json holds every fact")
});
pub static LIMITS: LazyLock<&Limits> = LazyLock::new(|| &FACTS.limits);

#[derive(Deserialize)]
struct Facts {
    limits: Limits,
    refused: HashMap<String, String>,
    said: HashMap<String, String>,
}

#[derive(Deserialize)]
pub struct Limits {
    /// Places that a search tells of.
    pub hits: usize,
    /// Transcripts it looks into, in one folder.
    pub files: usize,
    /// Bytes it reads there.
    pub bytes: u64,
    /// How long it may take, less than Python waits for this program.
    pub seconds: u64,
    /// Bytes of a compressed transcript, and of its text. One with more is not ours.
    pub thawed_bytes: u64,
    /// Letters shown before and after what was found.
    pub around: usize,
    /// Letters of what a place is, such as a tool's name.
    pub kind: usize,
    /// Letters of a time.
    pub when: usize,
    /// Letters of one request, reply, reply cut off and addition, as a session's exchanges show them.
    pub request: usize,
    pub reply: usize,
    pub heard: usize,
    pub added: usize,
    /// Letters of all the exchanges one call gives, and those kept free of it for what stands around.
    pub exchanges: i64,
    pub head_room: i64,
    pub newest: Newest,
}

/// The list of the newest sessions.
#[derive(Deserialize)]
pub struct Newest {
    /// Sessions it names.
    pub sessions: usize,
    /// Bytes and lines of the start of one, read for the first request.
    pub bytes: u64,
    pub lines: usize,
    /// Letters shown of that request.
    pub words: usize,
}

pub fn refused(why: &str) -> &'static str {
    &FACTS.refused[why]
}

pub fn say(name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[name], with)
}

/// One line without what cannot be printed, so that kept text cannot pass for a line of the answer.
pub fn plain(text: &str) -> String {
    let shown = |letter| if is_printable(letter) { letter } else { ' ' };
    one_line(&text.chars().map(shown).collect::<String>())
}
