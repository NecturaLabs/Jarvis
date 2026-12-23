//! Text cut and cleaned as Python does it.

use std::borrow::Cow;

use jarvis_tools_web::text::{is_printable, is_space, one_line};

/// `str.strip`.
pub fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

pub fn length(text: &str) -> usize {
    text.chars().count()
}

/// `text[:characters]`.
pub fn start(text: &str, characters: usize) -> &str {
    let end = text.char_indices().nth(characters);
    end.map_or(text, |(end, _)| &text[..end])
}

/// Without its last word, or whole when it is one word.
fn without_last_word(text: &str) -> &str {
    text.rsplit_once(' ').map_or(text, |(before, _)| before)
}

/// Cut to `limit` characters at the end of a word, with a `…`.
pub fn cut_with_word(text: String, limit: usize) -> String {
    if length(&text) <= limit {
        return text;
    }
    format!("{}…", without_last_word(start(&text, limit - 1)))
}

/// Cut to `limit` characters at the end of a sentence, else of a word: never in a word, unless one is
/// longer than the limit. A `…` ends a cut that leaves a sentence unfinished.
pub fn cut_at_word(text: String, limit: usize) -> String {
    let letters: Vec<char> = text.chars().collect();
    if letters.len() <= limit {
        return text;
    }
    let ends = |at: &usize| matches!(letters[at - 1], '.' | '!' | '?') && is_space(letters[*at]);
    if let Some(end) = (1..=limit).rev().find(ends).filter(|end| *end >= limit / 2) {
        return letters[..end].iter().collect();
    }
    let mut head = start(&text, limit - 1);
    if letters[limit - 1] != ' ' {
        head = without_last_word(head);
    }
    let kept = head.trim_end_matches([' ', ',', ';', ':', '-']);
    format!("{kept}…")
}

/// A control character other than a tab and a line end.
pub fn is_control(letter: char) -> bool {
    letter.is_ascii_control() && !matches!(letter, '\t' | '\n')
}

/// On one line, without control characters, cut to `limit` characters.
pub fn tidy(text: &str, limit: usize) -> String {
    let blank = |letter| if is_control(letter) { ' ' } else { letter };
    let line = one_line(&text.chars().map(blank).collect::<String>());
    if length(&line) <= limit {
        return line;
    }
    format!("{}…", start(&line, limit - 1).trim_end_matches(is_space))
}

/// On one line, with a space for each character that cannot be shown.
pub fn printable(text: &str) -> String {
    let blank = |letter| if is_printable(letter) { letter } else { ' ' };
    one_line(&text.chars().map(blank).collect::<String>())
}

/// `[a-z0-9][a-z0-9-]{0,39}`, whole: what a guide, a plugin or a marketplace may be called.
pub fn is_name(text: &str) -> bool {
    text.len() <= 40
        && !text.starts_with('-')
        && !text.is_empty()
        && text
            .bytes()
            .all(|byte| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'-'))
}

/// The tools that a `requires:` names, with commas or spaces between them.
pub fn tools(text: &str) -> Vec<String> {
    let is_tool = |word: &&str| {
        word.len() <= 40
            && word.starts_with(|first: char| first.is_ascii_lowercase())
            && word
                .bytes()
                .all(|byte| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'_'))
    };
    text.split(|letter| is_space(letter) || letter == ',')
        .filter(is_tool)
        .map(str::to_owned)
        .collect()
}

/// A file's name as Python holds it: a byte that is no text stands as a code of its own.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Name(Vec<u32>);

impl Name {
    pub fn of(bytes: &[u8]) -> Self {
        let mut codes = Vec::with_capacity(bytes.len());
        for chunk in bytes.utf8_chunks() {
            codes.extend(chunk.valid().chars().map(u32::from));
            codes.extend(chunk.invalid().iter().map(|byte| 0xdc00 + u32::from(*byte)));
        }
        Self(codes)
    }

    /// The name, when it is text.
    pub fn text(&self) -> Option<String> {
        self.0.iter().map(|code| char::from_u32(*code)).collect()
    }

    pub fn ends_with(&self, end: &str) -> bool {
        let end: Vec<u32> = end.chars().map(u32::from).collect();
        self.0.ends_with(&end)
    }

    /// Cut to `limit` characters, on one line.
    pub fn tidy(&self, limit: usize) -> Self {
        // A code that is no letter is no space and no control character either.
        let words = self.0.split(|code| {
            char::from_u32(*code).is_some_and(|letter| is_space(letter) || is_control(letter))
        });
        let words: Vec<&[u32]> = words.filter(|word| !word.is_empty()).collect();
        let mut line = words.join(&u32::from(' '));
        if line.len() > limit {
            line.truncate(limit - 1);
            if line.last() == Some(&u32::from(' ')) {
                line.pop();
            }
            line.push(u32::from('…'));
        }
        Self(line)
    }

    /// As it can be printed: as it is, or as Python's `repr` when it holds what cannot be shown.
    pub fn shown(&self) -> String {
        let text = self.text();
        if let Some(text) = text.filter(|text| text.chars().all(is_printable)) {
            return text;
        }
        let has = |letter: char| self.0.contains(&u32::from(letter));
        let quote = if has('\'') && !has('"') { '"' } else { '\'' };
        let mut shown = String::from(quote);
        for code in &self.0 {
            let written: Cow<'_, str> = match (char::from_u32(*code), code) {
                (Some('\n'), _) => "\\n".into(),
                (Some('\r'), _) => "\\r".into(),
                (Some('\t'), _) => "\\t".into(),
                (Some('\\'), _) => "\\\\".into(),
                (Some(letter), _) if letter == quote => format!("\\{letter}").into(),
                (Some(letter), _) if is_printable(letter) => letter.to_string().into(),
                (_, 0..=0xff) => format!("\\x{code:02x}").into(),
                (_, 0x100..=0xffff) => format!("\\u{code:04x}").into(),
                _ => format!("\\U{code:08x}").into(),
            };
            shown.push_str(&written);
        }
        shown.push(quote);
        shown
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_name_is_shown_as_python_shows_it() {
        for (name, shown) in [
            (&b"plain.md"[..], "plain.md"),
            (b"it's.md", "it's.md"),
            (b"it's\n.md", "\"it's\\n.md\""),
            (b"\xffa\\\x01'\".md", "'\\udcffa\\\\\\x01\\'\".md'"),
            ("a\u{200b}b".as_bytes(), "'a\\u200bb'"),
        ] {
            assert_eq!(Name::of(name).shown(), shown);
        }
        assert_eq!(Name::of(b" a \n b\x02c ").tidy(4).shown(), "a b…");
        assert!(Name::of(b"\xff") < Name::of("\u{e000}".as_bytes()));
    }

    #[test]
    fn a_text_is_cut_at_a_sentence_or_a_word() {
        let cut = |text: &str| cut_at_word(text.to_owned(), 12);
        assert_eq!(cut("One two. Three four."), "One two.");
        assert_eq!(cut("One. Two three four"), "One. Two…");
        assert_eq!(cut("Onetwothreefourfive"), "Onetwothree…");
        assert_eq!(cut("One two, - three"), "One two…");
        assert_eq!(cut("One two thr. x"), "One two thr.");
    }
}
