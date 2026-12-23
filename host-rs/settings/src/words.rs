//! Words as Python reads and writes them.

use jarvis_program::pyjson;
pub use jarvis_program::pyjson::{is_printable, quoted};
use serde_json::Value;

fn is_space(letter: char) -> bool {
    letter.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&letter)
}

/// Drops the white space around `words`: Python counts four control characters more than Rust.
pub fn strip(words: &str) -> &str {
    words.trim_matches(is_space)
}

/// The same words with one space between them.
pub fn collapsed(words: &str) -> String {
    let parts: Vec<_> = words
        .split(is_space)
        .filter(|part| !part.is_empty())
        .collect();
    parts.join(" ")
}

/// A sentence with each value in the place of its `{name}`, or of `{name:<8}` with spaces after it
/// up to that many characters. What a value holds is not looked at again.
pub fn filled(sentence: &str, about: &[(&str, &str)]) -> String {
    let mut parts = sentence.split('{');
    let mut whole = parts.next().unwrap_or_default().to_owned();
    for part in parts {
        let (name, after) = part.split_once('}').unwrap_or_default();
        let (name, width) = name.split_once(":<").unwrap_or((name, "0"));
        let value = about.iter().find(|(known, _)| *known == name);
        let value = value.map_or("", |(_, value)| value);
        let width = width.parse().unwrap_or(0);
        whole += &format!("{value:<width$}");
        whole += after;
    }
    whole
}

pub fn has_control(words: &str) -> bool {
    words
        .chars()
        .any(|letter| letter <= '\u{1f}' || letter == '\u{7f}')
}

/// What Python's `str` makes of a value. `bare` tells the text that stands for something other than
/// words, such as a number that no other type holds, and is shown without quotes.
pub fn shown(value: &Value, bare: fn(&str) -> Option<&str>) -> String {
    match value {
        Value::String(words) => bare(words).unwrap_or(words).to_owned(),
        _ => repr(value, bare),
    }
}

fn repr(value: &Value, bare: fn(&str) -> Option<&str>) -> String {
    match value {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(_) => pyjson::dumps(value),
        Value::String(words) => bare(words).map_or_else(|| quoted(words), str::to_owned),
        Value::Array(items) => {
            let items: Vec<_> = items.iter().map(|item| repr(item, bare)).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Object(items) => {
            let items = items.iter();
            let items: Vec<_> = items
                .map(|(key, item)| format!("{}: {}", quoted(key), repr(item, bare)))
                .collect();
            format!("{{{}}}", items.join(", "))
        }
    }
}
