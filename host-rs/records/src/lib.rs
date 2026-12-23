//! What is kept of each request in the files of the one who asked: its chat's transcript and how many
//! actions ran.

pub mod actions;
pub mod bytes;
pub mod transcript;
pub mod typed;

use std::time::SystemTime;

use bytes::{hex, random};

/// Where transcripts are kept, below the folder of the one who asked.
pub const TRANSCRIPTS: &str = "state/jarvis/transcripts";
pub const TRANSCRIPT: &str = "jsonl";
/// A transcript that was compressed while its chat was quiet.
pub const COLD: &str = "jsonl.zst";

/// The name of a new transcript: when it began, in UTC, and six hex digits.
pub fn new_session() -> anyhow::Result<String> {
    let at = jarvis_program::log::stamp(SystemTime::now());
    let digits: String = at.chars().filter(char::is_ascii_digit).take(14).collect();
    let (day, time) = digits.split_at(8);
    Ok(format!("{day}-{time}-{}", hex(&random::<3>()?)))
}

/// Whether `name` is the name of a transcript: a day, a time and six hex digits.
pub fn is_session(name: &str) -> bool {
    let mut parts = name.split('-');
    let mut next = |length: usize, fits: fn(&u8) -> bool| {
        parts
            .next()
            .is_some_and(|part| part.len() == length && part.bytes().all(|byte| fits(&byte)))
    };
    let is_name = next(8, u8::is_ascii_digit)
        && next(6, u8::is_ascii_digit)
        && next(6, |byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'));
    is_name && parts.next().is_none()
}
