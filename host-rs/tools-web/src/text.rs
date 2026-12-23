//! Text handled as Python handles it, since the model must read the same words from both.

use std::fmt::Write as _;

pub use jarvis_outgoing::text::{is_printable, is_space};

/// What Python's `\w` takes: a letter, a digit or another number, or `_`.
pub fn in_word(c: char) -> bool {
    use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};
    if c.is_ascii() {
        return c.is_ascii_alphanumeric() || c == '_';
    }
    matches!(
        c.general_category_group(),
        GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
    )
}

/// The first `characters` of a text, without a copy.
pub fn start(text: &str, characters: usize) -> &str {
    let end = text.char_indices().nth(characters);
    end.map_or(text, |(end, _)| &text[..end])
}

/// `text.strip()`.
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

/// How long a text is once its angle brackets are spelled out, as they are in what others wrote.
pub fn inert_chars(text: &str) -> usize {
    text.chars().map(inert).sum()
}

/// The longest start of a text that takes at most `room` characters then.
pub fn cut_inert(text: &str, room: usize) -> &str {
    let mut used = 0;
    let past = text.char_indices().find(|(_, c)| {
        used += inert(*c);
        used > room
    });
    past.map_or(text, |(end, _)| &text[..end])
}

fn inert(c: char) -> usize {
    if matches!(c, '<' | '>') { 4 } else { 1 }
}

/// `" ".join(text.split())`.
pub fn one_line(text: &str) -> String {
    let mut line = String::with_capacity(text.len());
    for word in text.split(is_space).filter(|word| !word.is_empty()) {
        if !line.is_empty() {
            line.push(' ');
        }
        line.push_str(word);
    }
    line
}

/// `text[:characters]`.
pub fn cut(mut text: String, characters: usize) -> String {
    if let Some((end, _)) = text.char_indices().nth(characters) {
        text.truncate(end);
    }
    text
}

/// `repr(number)`.
pub fn number(value: f64) -> String {
    let size = value.abs();
    if size == 0.0 || (1e-4..1e16).contains(&size) || !value.is_finite() {
        return format!("{value:?}");
    }
    let written = format!("{value:e}");
    let (digits, power) = written.split_once('e').unwrap_or((&written, "0"));
    let power: i32 = power.parse().unwrap_or_default();
    let sign = if power < 0 { '-' } else { '+' };
    format!("{digits}e{sign}{:02}", power.abs())
}

/// `urllib.parse.urlencode`: a space is a plus sign.
pub fn query(pairs: &[(&str, String)]) -> String {
    let mut written = String::new();
    for (name, value) in pairs {
        if !written.is_empty() {
            written.push('&');
        }
        form(&mut written, name);
        written.push('=');
        form(&mut written, value);
    }
    written
}

fn form(written: &mut String, text: &str) {
    for byte in text.bytes() {
        match byte {
            b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' | b'_' | b'.' | b'-' | b'~' => {
                written.push(byte.into());
            }
            b' ' => written.push('+'),
            _ => {
                let _ = write!(written, "%{byte:02X}");
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn numbers_are_written_as_python_writes_them() {
        for (value, written) in [
            (52.0, "52.0"),
            (-0.3, "-0.3"),
            (0.0001, "0.0001"),
            (0.00005, "5e-05"),
            (1e16, "1e+16"),
            (1.5e300, "1.5e+300"),
        ] {
            assert_eq!(number(value), written);
        }
    }

    #[test]
    fn a_line_has_single_spaces_and_whole_characters() {
        assert_eq!(one_line(" a\u{a0}\u{1f}b\n\tc\u{200b} "), "a b c\u{200b}");
        assert_eq!(cut("añb".into(), 2), "añ");
        assert_eq!(query(&[("q", "a b,~*ñ".into())]), "q=a+b%2C~%2A%C3%B1");
    }
}
