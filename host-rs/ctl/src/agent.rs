//! An answer as one line of JSON for an agent (`jarvis/cliout.py` writes that of a command in Python).

use jarvis_program::pyjson;
use jarvis_settings::words::strip;
use serde_json::{Map, Value};

use crate::logs;

logs::pattern!(COLOUR, r"\x1b\[[0-9;]*m");
/// Where Python's `splitlines` breaks a text.
pub const BREAKS: [char; 10] = [
    '\n', '\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}', '\u{2028}', '\u{2029}',
];

/// The answer of one that has none: the lines it says to people, without colour, and what it says as
/// errors.
pub fn lines(command: impl Into<Value>, said: &str, errors: &[String], code: u8) -> String {
    let lines = said.split(BREAKS).filter(|line| !strip(line).is_empty());
    let lines: Vec<_> = lines.map(|line| COLOUR.replace_all(line, "")).collect();
    let errors = errors.iter().flat_map(|error| error.split(BREAKS));
    let errors: Vec<_> = errors.filter(|line| !strip(line).is_empty()).collect();
    let after = [("output", lines.into()), ("errors", errors.into())];
    let after = after.map(|(name, value)| (name.to_owned(), value));
    written(command.into(), Map::new(), code, Map::from_iter(after))
}

/// The answer of a command that said something to people as errors, with its own fields when it did
/// its work all the same.
pub fn told(command: &str, fields: Map<String, Value>, errors: &[String], code: u8) -> String {
    let lines = errors.iter().flat_map(|error| error.split(BREAKS));
    let lines: Vec<_> = lines.filter(|line| !strip(line).is_empty()).collect();
    let after = (!lines.is_empty()).then(|| ("errors".to_owned(), lines.into()));
    written(command.into(), fields, code, after.into_iter().collect())
}

/// What gives an agent fields of its own when it is done, and no lines.
const HAS_FIELDS: [&str; 14] = [
    "archive",
    "doctor",
    "language",
    "logs",
    "memory",
    "migrate-paths",
    "plugins",
    "profile",
    "say",
    "speed",
    "status",
    "tools",
    "uninstall",
    "voice",
];

/// The answer of a command that was not done. `None` for a line that names none.
pub fn failed(command: Option<&str>, errors: &[String], code: u8) -> String {
    match command {
        Some(name) if HAS_FIELDS.contains(&name) => told(name, Map::new(), errors, code),
        name => lines(name, "", errors, code),
    }
}

fn written(
    command: Value,
    before: Map<String, Value>,
    code: u8,
    after: Map<String, Value>,
) -> String {
    let mut answer = Map::new();
    answer.insert("command".into(), command);
    answer.extend(before);
    answer.insert("ok".into(), (code == 0).into());
    answer.insert("exit".into(), code.into());
    answer.extend(after);
    pyjson::dumps_letters(&Value::Object(answer)) + "\n"
}
