//! Numbers and errors as Python writes them, in files and messages that must stay the same.

use std::io;

use jarvis_program::pyjson;
use jarvis_settings::words::quoted;
use serde_json::Value;

/// A number with at most `digits` digits that count, as `format(number, ".3g")` with 3.
pub fn general(number: f64, digits: usize) -> String {
    let short = |written: String| match written.contains('.') {
        true => written
            .trim_end_matches('0')
            .trim_end_matches('.')
            .to_owned(),
        false => written,
    };
    let written = format!("{:.*e}", digits - 1, number);
    let (figures, exponent) = written.split_once('e').unwrap_or((&written, "0"));
    let exponent: i32 = exponent.parse().unwrap_or_default();
    let after = i32::try_from(digits).unwrap_or(i32::MAX) - 1 - exponent;
    match usize::try_from(after) {
        Ok(after) if exponent >= -4 => short(format!("{number:.after$}")),
        _ => {
            let sign = if exponent < 0 { '-' } else { '+' };
            let exponent = exponent.unsigned_abs();
            format!("{}e{sign}{exponent:02}", short(figures.to_owned()))
        }
    }
}

/// A JSON value as `str` gives it.
pub fn text_of(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        other => shown(other),
    }
}

/// A JSON value as `repr` gives it.
fn shown(value: &Value) -> String {
    match value {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(_) => pyjson::dumps(value),
        Value::String(text) => quoted(text),
        Value::Array(all) => {
            let all: Vec<_> = all.iter().map(shown).collect();
            format!("[{}]", all.join(", "))
        }
        Value::Object(all) => {
            let entry = |(name, value): (&String, &Value)| {
                let (name, value) = (quoted(name), shown(value));
                format!("{name}: {value}")
            };
            let all: Vec<_> = all.iter().map(entry).collect();
            format!("{{{}}}", all.join(", "))
        }
    }
}

/// Whether Python takes a JSON value for true.
pub fn holds(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(yes) => *yes,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(text) => !text.is_empty(),
        Value::Array(all) => !all.is_empty(),
        Value::Object(all) => !all.is_empty(),
    }
}

/// What the system said about the file at `path`, as an `OSError` says it.
pub fn trouble(error: &io::Error, path: &str) -> String {
    match error.raw_os_error() {
        Some(code) => format!("[Errno {code}] {}: {}", reason(error), quoted(path)),
        None => error.to_string(),
    }
}

/// What the system said, without its number.
pub fn reason(error: &io::Error) -> String {
    let said = error.to_string();
    let number = error
        .raw_os_error()
        .map(|code| format!(" (os error {code})"));
    let bare = number.and_then(|number| said.strip_suffix(&number));
    bare.unwrap_or(&said).to_owned()
}

/// The lines of a text as `splitlines` finds them, which knows more ends of a line than Rust.
pub fn lines(text: &str) -> Vec<&str> {
    let ends = |letter: char| {
        matches!(
            letter,
            '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}'
                ..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}'
        )
    };
    let mut lines = Vec::new();
    let mut rest = text;
    while let Some(at) = rest.find(ends) {
        let (line, after) = rest.split_at(at);
        lines.push(line);
        let mut after = after.chars();
        if after.next() == Some('\r') && after.as_str().starts_with('\n') {
            after.next();
        }
        rest = after.as_str();
    }
    if !rest.is_empty() {
        lines.push(rest);
    }
    lines
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn numbers_are_as_short_as_in_python() {
        // Each from `format(number, f".{digits}g")`.
        for (number, digits, written) in [
            (0.0, 6, "0"),
            (1.0, 6, "1"),
            (12.28, 6, "12.28"),
            (12.345_678_9, 6, "12.3457"),
            (64.0, 6, "64"),
            (999_999.5, 6, "1e+06"),
            (0.000_123_456_78, 6, "0.000123457"),
            (0.000_01, 6, "1e-05"),
            (4.0, 3, "4"),
            (4.8828125, 3, "4.88"),
            (1024.0, 3, "1.02e+03"),
            (999.6, 3, "1e+03"),
            (100.0, 3, "100"),
        ] {
            assert_eq!(general(number, digits), written);
        }
    }

    #[test]
    fn values_are_written_as_in_python() {
        let value = json!([1, 2.5, "it's", null, true, {"a": []}, 1e16]);
        let said = r#"[1, 2.5, "it's", None, True, {'a': []}, 1e+16]"#;
        assert_eq!(text_of(&value), said);
        assert_eq!(text_of(&json!("it's")), "it's");
    }

    #[test]
    fn a_line_ends_where_it_does_in_python() {
        let text = "a\r\nb\rc\n\nd\u{b}e\u{85}f\u{2028}g\u{1c}";
        assert_eq!(lines(text), ["a", "b", "c", "", "d", "e", "f", "g"]);
        assert!(lines("").is_empty());
        assert_eq!(lines("a\u{1f}b"), ["a\u{1f}b"]);
    }

    #[test]
    fn an_error_says_what_and_where() {
        let error = std::fs::read("/nonexistent/it's").unwrap_err();
        let said = "[Errno 2] No such file or directory: \"/nonexistent/it's\"";
        assert_eq!(trouble(&error, "/nonexistent/it's"), said);
    }
}
