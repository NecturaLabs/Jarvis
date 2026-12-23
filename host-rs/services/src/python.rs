//! Numbers and errors as Python writes them, in files and messages that must stay the same.

use std::io;

pub use jarvis_program::python::{general, holds, text_of};
use jarvis_settings::words::quoted;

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
    use super::*;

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
