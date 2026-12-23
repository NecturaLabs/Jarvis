//! One line, checked as `jarvis_host/childlog.py` checks that of a program it trusts.

use std::{process, thread};

use jarvis_contracts::{Json, LOGS};
use jarvis_program::pyjson;
use jiff::{SignedDuration, Timestamp, ZonedDateTime, tz::TimeZone};
use serde_json::{Map, Value};

use crate::{Labels, severity};

const CHECKED: Json = LOGS.at("checked");
const MSG_CHARS: usize = CHECKED.at("msg_chars").whole();
const EXC_CHARS: usize = CHECKED.at("exc_chars").whole();
/// Read past those, longer than any secret.
const AHEAD: usize = CHECKED.at("looked_at_chars").whole();
const MOST_FIELDS: usize = CHECKED.at("fields").whole();
/// How far a line's time may be off before it is not believed.
const CLOCK: SignedDuration = SignedDuration::from_secs(CHECKED.at("clock_s").whole() as i64);
const LEVELS: [&str; 5] = LOGS.at("levels").list();
const OUTCOMES: [&str; 6] = LOGS.at("outcomes").list();
/// Children whose lines a program passes on, which keep their name (`_BESIDE` in `childlog.py`).
const BESIDE: [&str; 1] = ["jarvis-reader"];
const NOT_A_CODE: &str = "not-a-code";
/// What a line says in a place of its own. The rest are the fields of its event.
const CORE: [&str; 14] = [
    "ts", "level", "logger", "msg", "process", "pid", "thread", "exc", "event", "request",
    "session", "account", "channel", "source",
];

/// A line as it goes into the file.
pub struct Line {
    pub at: ZonedDateTime,
    pub level: u8,
    /// Whose share of the day it takes. `None` when it is about no request.
    pub whose: Option<String>,
    entry: Map<String, Value>,
}

impl Line {
    /// `None` when `said` is no object of JSON.
    pub fn read(said: &str, labels: &Labels, process: &str, now: Timestamp) -> Option<Self> {
        let said: Map<String, Value> = serde_json::from_str(said).ok()?;
        let word = |name: &str| said.get(name).and_then(Value::as_str);
        let at = when(word("ts"), now).to_zoned_datetime(TimeZone::system());
        let level = word("level").filter(|level| LEVELS.contains(level));
        let level = level.unwrap_or("INFO");

        let mut entry = Map::new();
        let mut put = |name: &str, value: Value| entry.insert(name.to_owned(), value);
        put("ts", stamp(&at).into());
        put("level", level.into());
        let msg = shown(word("msg").unwrap_or_default(), MSG_CHARS);
        put("msg", msg.replace('\n', " ").into());
        let beside = word("process").filter(|name| BESIDE.contains(name));
        let pid = said.get("pid").and_then(Value::as_u64).unwrap_or(0);
        put("process", beside.unwrap_or(process).into());
        put("pid", beside.map_or(process::id().into(), |_| pid.into()));
        for (name, label) in [
            ("request", &labels.request),
            ("session", &labels.session),
            ("account", &labels.account),
            ("channel", &labels.channel),
            ("source", &labels.source),
        ] {
            let fits = if name == "request" {
                is_request
            } else {
                is_code
            };
            let own = word(name).filter(|own| fits(own));
            if let Some(label) = own.or(Some(label)).filter(|label| fits(label)) {
                put(name, label.into());
            }
        }
        if let Some(event) = word("event").filter(|event| is_event(event)) {
            put("event", event.into());
        }
        if let Some(logger) = word("logger").filter(|logger| is_code(logger)) {
            put("logger", logger.into());
        }
        let here = thread::current();
        let thread = word("thread").or(here.name());
        if let Some(thread) = thread.filter(|thread| is_code(thread)) {
            put("thread", thread.into());
        }
        let fields = said
            .iter()
            .filter(|(name, value)| !CORE.contains(&name.as_str()) && !value.is_null())
            .filter(|(name, _)| is_field(name))
            .filter(|(name, value)| {
                *name != "outcome" || value.as_str().is_some_and(|it| OUTCOMES.contains(&it))
            });
        for (name, value) in fields.take(MOST_FIELDS) {
            put(name, code(value));
        }
        if let Some(exc) = word("exc").filter(|exc| !exc.is_empty()) {
            put("exc", shown(exc, EXC_CHARS).into());
        }

        let label = |name: &str| entry.get(name).and_then(Value::as_str);
        let whose = label("request").map(|_| match label("account") {
            Some(account) => account.to_owned(),
            None => format!("{process}/{}", label("channel").unwrap_or_default()),
        });
        Some(Self {
            at,
            level: severity(level),
            whose,
            entry,
        })
    }

    /// How many lines before it its program had to drop.
    pub fn dropped(&self) -> u64 {
        let dropped = self.entry.get("dropped");
        dropped.and_then(Value::as_u64).unwrap_or(0)
    }

    pub fn say_dropped(&mut self, lines: u64) {
        self.entry.insert("dropped".into(), lines.into());
    }

    /// With the end of the line.
    pub fn text(self) -> String {
        pyjson::dumps_letters(&self.entry.into()) + "\n"
    }
}

/// A time as Python's log has it: local, to the millisecond, with its offset.
pub fn stamp(at: &ZonedDateTime) -> String {
    at.strftime("%Y-%m-%dT%H:%M:%S%.3f%:z").to_string()
}

/// The time a line says, or now when it says none that can be. One from tomorrow would begin the
/// next day's file, and remove what belongs to today.
fn when(said: Option<&str>, now: Timestamp) -> Timestamp {
    let said = said.and_then(|said| said.parse::<Timestamp>().ok());
    said.filter(|said| now.duration_since(*said) < CLOCK)
        .map_or(now, |said| said.min(now))
}

/// `text` without secrets and control characters, and cut.
fn shown(text: &str, most: usize) -> String {
    // Masked before it is cut: half a login has no shape that shows it. What comes much later is
    // left out first, so that a long line takes no time.
    let near: String = text.chars().take(most + AHEAD).collect();
    let masked = jarvis_secrets::masked(&jarvis_secrets::visible(&near));
    let plain = |letter: char| match letter {
        '\n' => letter,
        '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}' => ' ',
        _ if letter.is_control() || letter.is_whitespace() => ' ',
        _ => letter,
    };
    masked.chars().map(plain).take(most).collect()
}

/// A value as a line may hold it: a number, yes or no, or a code.
fn code(value: &Value) -> Value {
    match value {
        Value::Bool(_) => value.clone(),
        Value::Number(number) if !number.is_f64() => value.clone(),
        Value::Number(number) => {
            let number = number.as_f64().unwrap_or_default();
            format!("{number:.3}").parse().unwrap_or(number).into()
        }
        Value::String(word) if is_code(word) => value.clone(),
        _ => NOT_A_CODE.into(),
    }
}

// These are the `patterns` of the contract.

fn is_request(text: &str) -> bool {
    (8..=32).contains(&text.len())
        && text
            .bytes()
            .all(|it| matches!(it, b'0'..=b'9' | b'a'..=b'f'))
}

fn is_code(text: &str) -> bool {
    let fits = |byte: u8| byte.is_ascii_alphanumeric() || b"_.:/+*-".contains(&byte);
    (1..=96).contains(&text.len()) && text.bytes().all(fits)
}

fn is_name(text: &str) -> bool {
    let fits = |byte: u8| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'_');
    text.starts_with(|first: char| first.is_ascii_lowercase()) && text.bytes().all(fits)
}

fn is_field(text: &str) -> bool {
    text.len() <= 32 && is_name(text)
}

fn is_event(text: &str) -> bool {
    (2..=5).contains(&text.split('.').count()) && text.split('.').all(is_name)
}
