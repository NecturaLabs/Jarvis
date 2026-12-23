//! What the prompt says of the earlier chats of an account: the newest, each by its tag and the
//! first words the user wrote in it (ADR 0037). The part of `jarvis/transcript.py` that reads them.

use std::{collections::HashMap, io::Read as _, path::Path};

use jarvis_contracts::TEXTS;
use jiff::{Timestamp, tz::TimeZone};
use rustix::fs::OFlags;
use ruzstd::decoding::StreamingDecoder;
use serde_json::Value;

use super::transcript::{OWN, folder};
use crate::{
    store::{
        chats::{COLD, TRANSCRIPT, is_session},
        inside::Inside,
    },
    words::{is_printable, split},
};

const HEAD: &str = TEXTS.at("prompt").at("earlier_chats").words();
/// How many are named, out of the newest that are looked at.
const NAMED: usize = 8;
const LOOKED_AT: usize = 64;
/// Letters of the first words of each.
const LONGEST: usize = 100;
/// How far into a transcript its first request is looked for.
const LINES: usize = 40;
const BYTES: usize = 4 * 1024 * 1024;

/// An empty text when there are none. An error: a part of the way to them is a link.
pub fn earlier(profile: &Path, but: &str, zone: &TimeZone) -> anyhow::Result<String> {
    let folder = folder(profile)?;
    // By name, and that is by time. One that is there both ways is read as it was put back.
    let mut found: HashMap<String, &str> = HashMap::new();
    for name in folder.names()? {
        let Ok(name) = String::from_utf8(name?) else {
            continue;
        };
        let Some((session, ending)) = name.split_once('.') else {
            continue;
        };
        let kind = [TRANSCRIPT, COLD].into_iter().find(|kind| *kind == ending);
        if let Some(kind) = kind.filter(|_| is_session(session)) {
            let known = found.entry(session.to_owned()).or_insert(kind);
            if kind == TRANSCRIPT {
                *known = kind;
            }
        }
    }
    let mut sessions: Vec<_> = found.into_iter().collect();
    sessions.sort_unstable_by(|one, other| other.cmp(one));
    let rows: Vec<String> = sessions
        .iter()
        .take(LOOKED_AT)
        .filter(|(session, _)| session != but)
        .filter_map(|(session, kind)| {
            let (began, words) = first_request(&start(&folder, session, kind)?)?;
            let day = began.to_zoned_datetime(zone.clone()).strftime("%b %-d");
            Some(format!(
                "- {day} [{}]: {words}",
                &session[session.len() - 6..]
            ))
        })
        .take(NAMED)
        .collect();
    if rows.is_empty() {
        return Ok(String::new());
    }
    // Also the user's own words can repeat those of others, so they stand as data.
    let rows = rows.join("\n").replace('<', "&lt;").replace('>', "&gt;");
    Ok(format!(
        "\n\n{HEAD}\n<data origin=\"transcript\">{rows}</data>"
    ))
}

/// The start of a transcript, without a line that is cut short there.
fn start(folder: &Inside, session: &str, kind: &str) -> Option<Vec<u8>> {
    let file = folder
        .file(&format!("{session}.{kind}"), OFlags::RDONLY)
        .ok()?;
    if !file.metadata().ok()?.is_file() {
        return None;
    }
    let most = BYTES as u64 + 1;
    let mut read = Vec::new();
    if kind == COLD {
        let whole = StreamingDecoder::new(file).ok()?;
        whole.take(most).read_to_end(&mut read).ok()?;
    } else {
        file.take(most).read_to_end(&mut read).ok()?;
    }
    if read.len() > BYTES {
        read.truncate(BYTES);
        let whole = read.iter().rposition(|byte| *byte == b'\n').unwrap_or(0);
        read.truncate(whole);
    }
    Some(read)
}

/// When it began, and the user's first words. One that began with pasted text has no name: that may
/// be the words of others.
fn first_request(start: &[u8]) -> Option<(Timestamp, String)> {
    let lines = start.split(|byte| *byte == b'\n');
    for line in lines.filter(|line| !line.is_empty()).take(LINES) {
        let Ok(line) = serde_json::from_slice::<Value>(line) else {
            continue;
        };
        let is_request = line["type"] == "user"
            && line["origin"] == OWN
            && line["steering"] != true
            && line.get("message").is_some()
            && line.get("toolUseResult").is_none();
        if !is_request {
            continue;
        }
        if line["pasted"].as_u64().is_some_and(|letters| letters > 0) {
            return None;
        }
        let words = line["words"].as_str().unwrap_or_default();
        let words = words.replace(|letter| !is_printable(letter), " ");
        let words = split(&words).collect::<Vec<_>>().join(" ");
        if words.is_empty() {
            continue;
        }
        let began = line["timestamp"].as_str()?.parse().ok()?;
        let cut = words.char_indices().nth(LONGEST);
        let words = cut.map_or_else(|| words.clone(), |(end, _)| format!("{}...", &words[..end]));
        return Some((began, words));
    }
    None
}

#[cfg(test)]
mod tests {
    use std::fs;

    use anyhow::Context as _;
    use jarvis_system::folder::Private;

    use super::*;
    use crate::store::chats::TRANSCRIPTS;

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");

    /// `tests/test_webchat_engine_cases.py` holds Python to the same.
    #[test]
    fn earlier_chats_are_named_as_in_python() -> anyhow::Result<()> {
        let cases: Value = serde_json::from_str(CASES)?;
        let cases = cases["earlier"].as_array().context("no cases")?;
        assert!(!cases.is_empty());
        for case in cases {
            let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
            let folder = place.path().join(TRANSCRIPTS);
            fs::create_dir_all(&folder)?;
            for (name, text) in case["files"].as_object().context("no files")? {
                let text = text.as_str().context("no text")?;
                let bytes = match text.strip_prefix("hex:") {
                    Some(hex) => jarvis_records::bytes::unhex(hex)?,
                    None => text.into(),
                };
                fs::write(folder.join(name), bytes)?;
            }
            let zone = TimeZone::get(case["zone"].as_str().context("no zone")?)?;
            let but = case["but"].as_str().context("no chat")?;
            assert_eq!(earlier(place.path(), but, &zone)?, case["told"], "{case}");
        }
        Ok(())
    }

    #[test]
    fn earlier_chats_behind_a_link_are_not_told() -> anyhow::Result<()> {
        for name in ["state", "state/jarvis", TRANSCRIPTS] {
            let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
            let (mine, theirs) = (place.path().join("mine"), place.path().join("theirs"));
            fs::create_dir_all(theirs.join(TRANSCRIPTS))?;
            let link = mine.join(name);
            fs::create_dir_all(link.parent().context("no folder")?)?;
            std::os::unix::fs::symlink(theirs.join(name), link)?;
            assert!(earlier(&mine, "", &TimeZone::UTC).is_err(), "{name}");
        }
        Ok(())
    }
}
