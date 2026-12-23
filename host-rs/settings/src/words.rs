//! Words as Python reads and writes them.

use jarvis_program::pyjson;
use serde_json::Value;
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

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

pub fn is_printable(letter: char) -> bool {
    use GeneralCategoryGroup::{Other, Separator};
    letter == ' ' || !matches!(letter.general_category_group(), Other | Separator)
}

pub fn has_control(words: &str) -> bool {
    words
        .chars()
        .any(|letter| letter <= '\u{1f}' || letter == '\u{7f}')
}

/// A text as `repr` shows it.
pub fn quoted(words: &str) -> String {
    let quote = if words.contains('\'') && !words.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut shown = String::from(quote);
    for letter in words.chars() {
        match letter {
            '\n' => shown.push_str("\\n"),
            '\r' => shown.push_str("\\r"),
            '\t' => shown.push_str("\\t"),
            '\\' => shown.push_str("\\\\"),
            _ if letter == quote => shown.extend(['\\', letter]),
            _ if is_printable(letter) => shown.push(letter),
            _ => match u32::from(letter) {
                code @ 0..=0xff => shown.push_str(&format!("\\x{code:02x}")),
                code @ 0x100..=0xffff => shown.push_str(&format!("\\u{code:04x}")),
                code => shown.push_str(&format!("\\U{code:08x}")),
            },
        }
    }
    shown.push(quote);
    shown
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
