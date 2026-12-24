//! The day of a session and the first words the user asked in it, by which a list tells sessions apart.

use jarvis_tools_web::text::cut;
use jiff::{Timestamp, tz::TimeZone};
use serde_json::{Map, Value};

use super::{
    OWN,
    words::{LIMITS, plain},
};
use crate::words as given;

/// The day in `zone`, and the user's own words of the first request that has any. `None` when the start
/// of the transcript holds no such request.
pub fn request(start: &[u8], zone: &TimeZone) -> Option<(String, String)> {
    let lines = start.split(|byte| *byte == b'\n');
    lines
        .take(LIMITS.newest.lines)
        .find_map(|line| read(line, zone))
}

fn read(line: &[u8], zone: &TimeZone) -> Option<(String, String)> {
    let record: Map<String, Value> = serde_json::from_slice(line).ok()?;
    let holds = |name: &str| match record.get(name) {
        None | Some(Value::Null | Value::Bool(false)) => false,
        Some(Value::Number(count)) => count.as_f64() != Some(0.0),
        Some(Value::String(text)) => !text.is_empty(),
        Some(_) => true,
    };
    let is_request = given(&record, "type") == "user"
        && !holds("steering")
        && !holds("scheduled")
        && record.contains_key("message")
        && given(&record, "origin") == OWN
        && !record.contains_key("toolUseResult");
    if !is_request {
        return None;
    }
    let mut words = plain(given(&record, "words"));
    if words.is_empty() && holds("pasted") {
        // Older records keep a paste out of the user's words, so one that was all paste has none.
        let text = record
            .get("message")
            .and_then(|it| it.pointer("/content/0/text"));
        words = plain(text.and_then(Value::as_str).unwrap_or_default());
    }
    if words.is_empty() {
        return None;
    }
    let begun: Timestamp = given(&record, "timestamp").parse().ok()?;
    let day = begun.to_zoned_datetime(zone.clone());
    let day = day.strftime("%b %-d").to_string();
    let mut shown = cut(words.clone(), LIMITS.newest.words);
    if shown.len() < words.len() {
        shown.push_str("...");
    }
    Some((day, shown))
}
