//! The earlier sessions that the prompt names, each by its day, its tag and the first words the user
//! asked in it.

use std::{path::Path, sync::LazyLock};

use jarvis_program::words::fill;
use jiff::{Timestamp, tz::TimeZone};
use serde::Deserialize;
use serde_json::{Map, Value};

use super::{OWN, kept::Kept, words::say};
use crate::{notes::printed, words as given};

/// Of the start of a transcript, read for its first request.
const MOST_BYTES: u64 = 4 * 1024 * 1024;

static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    #[derive(Deserialize)]
    struct Prompt {
        earlier: Facts,
    }
    let prompt = include_str!("../../../../contracts/prompt.json");
    let prompt: Prompt = serde_json::from_str(prompt).expect("the contracts are JSON");
    prompt.earlier
});

#[derive(Deserialize)]
struct Facts {
    most: Most,
    said: String,
    alone: String,
    with_sandbox: String,
    line: String,
}

#[derive(Deserialize)]
struct Most {
    sessions: usize,
    files: usize,
    lines: usize,
    characters: usize,
}

/// When a session began, and the user's own words of its first request. A pasted text names none.
fn first(text: &[u8]) -> Option<(String, String)> {
    let lines = text.split(|byte| *byte == b'\n').take(FACTS.most.lines);
    for line in lines {
        let Ok(record) = serde_json::from_slice::<Map<String, Value>>(line) else {
            continue;
        };
        let holds = |name: &str| match record.get(name) {
            None | Some(Value::Null | Value::Bool(false)) => false,
            Some(Value::Number(count)) => count.as_f64() != Some(0.0),
            Some(Value::String(text)) => !text.is_empty(),
            Some(_) => true,
        };
        let is_request = given(&record, "type") == "user"
            && !holds("steering")
            && record.contains_key("message")
            && given(&record, "origin") == OWN
            && !record.contains_key("toolUseResult");
        if !is_request {
            continue;
        }
        if holds("pasted") {
            return None;
        }
        let mut words = printed(given(&record, "words"));
        if words.is_empty() {
            continue;
        }
        if let Some((end, _)) = words.char_indices().nth(FACTS.most.characters) {
            words.truncate(end);
            words.push_str("...");
        }
        return Some((given(&record, "timestamp").to_owned(), words));
    }
    None
}

/// The list for the prompt of the newest sessions in `folders`, each with its mark, but `skip`. The
/// first folder is the one in use. Empty when there are none.
pub fn note(folders: &[(&str, &Path)], skip: &str) -> String {
    let zone = TimeZone::system();
    let opened = folders
        .iter()
        .filter_map(|(mark, folder)| Some((*mark, Kept::open(folder).ok()?)));
    let opened: Vec<_> = opened.collect();
    let sessions = opened.iter().flat_map(|(mark, kept)| {
        let newest = kept.sessions.iter().take(FACTS.most.files);
        newest.map(move |session| (*mark, kept, session))
    });
    let mut sessions: Vec<_> = sessions.collect();
    sessions.sort_by(|(.., one), (.., other)| other.name.cmp(&one.name));
    let lines = sessions
        .into_iter()
        .filter(|(.., session)| session.name != skip);
    let lines = lines.filter_map(|(mark, kept, session)| {
        let (when, words) = first(&kept.start(session, MOST_BYTES))?;
        let day = when
            .parse::<Timestamp>()
            .ok()?
            .to_zoned_datetime(zone.clone());
        let day = day.strftime("%b %-d").to_string();
        let place = if mark.is_empty() {
            String::new()
        } else {
            say("where", &[("where", mark)])
        };
        let with = [
            ("day", &*day),
            ("tag", session.tag()),
            ("where", &place),
            ("words", &words),
        ];
        Some(fill(&FACTS.line, &with))
    });
    let lines: Vec<_> = lines.take(FACTS.most.sessions).collect();
    if lines.is_empty() {
        return String::new();
    }
    let apart = if folders.len() > 1 {
        &FACTS.with_sandbox
    } else {
        &FACTS.alone
    };
    let listed = lines.join("\n").replace('<', "&lt;").replace('>', "&gt;");
    let with = [("apart", &**apart), ("listed", &listed)];
    fill(&FACTS.said, &with)
}
