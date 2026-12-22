//! The events of a run as lines of JSON, as they come and as its file keeps them.

use std::{
    fs::File,
    io::{self, BufRead as _, BufReader},
    path::Path,
};

use bytes::Bytes;
use jarvis_contracts::CHOICES;
use serde::Deserialize;
use serde_json::Value;

/// Heard now or never: without a number of the run's, and never kept.
pub const LIVE: [&str; 2] = CHOICES.at("run_live").list();

/// What this program reads of an event. The rest is for the page.
#[derive(Default, Deserialize)]
#[serde(default)]
struct Head {
    #[serde(rename = "type")]
    kind: Value,
    seq: Value,
    accepted: Value,
    title: Value,
}

/// An event with its number. One without is heard now or never.
pub struct Event {
    pub seq: Option<u64>,
    /// The name of the chat, which it may tell.
    pub title: Option<String>,
    pub line: Bytes,
}

impl Event {
    /// An event as it was made.
    pub fn made(line: Bytes) -> Self {
        let head: Head = serde_json::from_slice(&line).unwrap_or_default();
        let is_live = head.kind.as_str().is_some_and(|kind| LIVE.contains(&kind));
        Self {
            seq: head.seq.as_u64().filter(|seq| *seq > 0 && !is_live),
            title: match head.title {
                Value::String(title) if head.kind == "started" => Some(title),
                _ => None,
            },
            line,
        }
    }
}

/// The numbered events of a run's file, in order. Damaged lines are left out, and so is one that a
/// crash cut short.
pub struct Journal(BufReader<File>);

impl Journal {
    pub fn open(file: &Path) -> io::Result<Self> {
        Ok(Self(BufReader::new(File::open(file)?)))
    }
}

impl Iterator for Journal {
    type Item = (u64, Bytes);

    fn next(&mut self) -> Option<Self::Item> {
        loop {
            let mut line = Vec::new();
            self.0.read_until(b'\n', &mut line).ok()?;
            if line.last() != Some(&b'\n') {
                return None;
            }
            let Ok(head) = serde_json::from_slice::<Head>(&line) else {
                continue;
            };
            let Some(seq) = head.seq.as_u64().filter(|seq| *seq > 0) else {
                continue;
            };
            // Older files hold words that could still be replaced. Only their number may be told.
            let is_draft = head.kind == "draft" || head.kind == "text" && head.accepted != true;
            let line = if is_draft {
                format!("{{\"type\": \"progress\", \"phase\": \"generating\", \"seq\": {seq}}}\n")
                    .into()
            } else {
                line.into()
            };
            return Some((seq, line));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_older_file_tells_no_words_that_were_not_final() {
        let name = format!("jarvis-web-{}", crate::store::token().unwrap());
        let file = std::env::temp_dir().join(name);
        let lines = [
            r#"{"type": "draft", "text": "secret", "seq": 1}"#,
            r#"{"type": "text", "text": "secret", "seq": 2}"#,
            r#"{"type": "text", "text": "said", "accepted": true, "seq": 3}"#,
            r#"{"type": "text", "te"#,
            r#"{"type": "audio", "data": "AAAA"}"#,
            r#"{"type": "done", "seq": 4}"#,
            r#"{"type": "done", "seq": 5"#,
        ];
        std::fs::write(&file, lines.join("\n")).unwrap();
        let told = Journal::open(&file).unwrap();
        let told: Vec<_> = told
            .map(|(seq, line)| (seq, String::from_utf8(line.into()).unwrap()))
            .collect();
        std::fs::remove_file(&file).unwrap();
        let generating = |seq| {
            let words = r#"{"type": "progress", "phase": "generating", "seq": "#;
            (seq, format!("{words}{seq}}}\n"))
        };
        let said = |seq, at: usize| (seq, format!("{}\n", lines[at]));
        assert_eq!(told, [generating(1), generating(2), said(3, 2), said(4, 5)]);
    }
}
