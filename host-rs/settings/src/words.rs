//! Words as Python reads and writes them.

pub use jarvis_program::pyjson::{is_printable, quoted};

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

pub fn has_control(words: &str) -> bool {
    words
        .chars()
        .any(|letter| letter <= '\u{1f}' || letter == '\u{7f}')
}
