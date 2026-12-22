//! Text in lines of a width, broken where Python's `textwrap` breaks it.

use std::{collections::VecDeque, sync::LazyLock};

use fancy_regex::Regex;

/// The next piece of a text that is not broken: white space, a dash between words, or a word up
/// to where it may be split at a hyphen.
static PIECE: LazyLock<Regex> = LazyLock::new(|| {
    let (letter, before) = (r"[^\d\W]", r#"[\w!"'&.,?]"#);
    let hyphen = format!("-(?:(?<={letter}{{2}}-)|(?<={letter}-{letter}-))(?={letter}-?{letter})");
    let word = format!(r"[^ ]+?(?:{hyphen}|(?= |\z)|(?<={before})(?=-{{2,}}\w))");
    let pattern = format!(r"\G(?: +|(?<={before})-{{2,}}(?=\w)|{word})");
    #[expect(
        clippy::expect_used,
        reason = "the pattern is fixed, and every test reads it"
    )]
    Regex::new(&pattern).expect("a pattern")
});

fn pieces(text: &str) -> VecDeque<String> {
    let mut found = VecDeque::new();
    let mut at = 0;
    while at < text.len() {
        let end = match PIECE.find_from_pos(text, at) {
            Ok(Some(piece)) if piece.end() > at => piece.end(),
            _ => text.len(),
        };
        found.push_back(text[at..end].to_owned());
        at = end;
    }
    found
}

fn long(text: &str) -> usize {
    text.chars().count()
}

/// The lines of a text whose words have one space between them.
pub fn wrapped(text: &str, width: usize) -> Vec<String> {
    let mut left = pieces(text);
    let mut lines: Vec<String> = Vec::new();
    while !left.is_empty() {
        let mut line = String::new();
        if !lines.is_empty() {
            left.pop_front_if(|piece| piece.trim().is_empty());
        }
        while let Some(piece) = left.pop_front_if(|piece| long(&line) + long(piece) <= width) {
            line.push_str(&piece);
        }
        // A word that fits no line fills this one.
        if let Some(word) = left.pop_front_if(|piece| long(piece) > width) {
            let room = width - long(&line);
            let (now, later) = split(&word, room);
            line.push_str(now);
            left.push_front(later.to_owned());
        }
        let line = line.trim_end();
        if !line.is_empty() {
            lines.push(line.to_owned());
        }
    }
    lines
}

/// Cuts a word after `room` letters, or after the last hyphen before that.
fn split(word: &str, room: usize) -> (&str, &str) {
    let end = word
        .char_indices()
        .nth(room)
        .map_or(word.len(), |(at, _)| at);
    let hyphen = word[..end].rfind('-');
    let hyphen = hyphen.filter(|&at| word[..at].contains(|letter| letter != '-'));
    word.split_at(hyphen.map_or(end, |at| at + 1))
}

#[cfg(test)]
mod tests {
    use super::wrapped;

    /// Each as Python's `textwrap.wrap` breaks it; the help pages are compared in
    /// `tests/test_ctl_program.py`.
    #[test]
    fn lines_break_where_python_breaks_them() {
        for (text, width, lines) in [
            ("", 5, &[][..]),
            (
                "a well-known one-shot -- use --all-output",
                12,
                &["a well-known", "one-shot --", "use --all-", "output"],
            ),
            (
                "JARVIS_AGENT_FORMAT=1 é",
                8,
                &["JARVIS_A", "GENT_FOR", "MAT=1 é"],
            ),
            ("x a-b-c end--then", 6, &["x", "a-b-c", "end--", "then"]),
            (
                "on/off <a>-<b> 24-hour",
                9,
                &["on/off", "<a>-<b>", "24-hour"],
            ),
        ] {
            assert_eq!(wrapped(text, width), lines, "{text}");
        }
    }
}
