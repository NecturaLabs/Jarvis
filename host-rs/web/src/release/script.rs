//! Which parts of a script or a style are only words: a string, a comment, a pattern. What stands there
//! loads nothing.
//!
//! It is read loosely. Were a part taken for words by mistake, a file would be missing on the page, and no
//! more: what a site may reach is held by its policy (`contracts/page.json`, `site_policy`).

use std::ops::Range;

/// Words after which a slash begins a pattern and divides nothing.
const BEFORE_PATTERN: [&str; 14] = [
    "return",
    "typeof",
    "case",
    "in",
    "of",
    "do",
    "else",
    "void",
    "delete",
    "throw",
    "new",
    "instanceof",
    "yield",
    "await",
];

/// The places in a text that are words, in their order.
pub struct Words(Vec<Range<usize>>);

struct Reads<'a> {
    text: &'a str,
    at: usize,
    words: Vec<Range<usize>>,
    /// The braces open in each `${` of a text between backticks.
    inside: Vec<usize>,
    /// Where the last sign that counts ends.
    last: usize,
}

impl Words {
    pub fn of_script(text: &str) -> Self {
        let mut reads = Reads::new(text);
        while let Some(byte) = reads.byte(reads.at) {
            match byte {
                b'"' | b'\'' => reads.string(byte),
                b'`' => reads.template(),
                b'/' => reads.slash(),
                b'{' | b'}' => reads.brace(byte),
                _ => reads.passes(),
            }
        }
        Self(reads.words)
    }

    pub fn of_style(text: &str) -> Self {
        let mut reads = Reads::new(text);
        while let Some(byte) = reads.byte(reads.at) {
            match byte {
                b'"' | b'\'' => reads.string(byte),
                b'/' if reads.byte(reads.at + 1) == Some(b'*') => reads.to("*/"),
                _ => reads.passes(),
            }
        }
        Self(reads.words)
    }

    pub fn has(&self, at: usize) -> bool {
        let before = self.0.partition_point(|part| part.start <= at);
        before > 0 && self.0[before - 1].contains(&at)
    }
}

impl<'a> Reads<'a> {
    fn new(text: &'a str) -> Self {
        Self {
            text,
            at: 0,
            words: Vec::new(),
            inside: Vec::new(),
            last: 0,
        }
    }

    fn byte(&self, at: usize) -> Option<u8> {
        self.text.as_bytes().get(at).copied()
    }

    fn passes(&mut self) {
        let is_gap = self
            .byte(self.at)
            .is_some_and(|it| it.is_ascii_whitespace());
        self.at += 1;
        if !is_gap {
            self.last = self.at;
        }
    }

    /// Goes on at `end`; what lies between is words.
    fn is_words(&mut self, start: usize, end: usize, next: usize) {
        self.words.push(start..end);
        self.at = next;
    }

    /// A comment, up to its end or that of the text.
    fn to(&mut self, end: &str) {
        let start = self.at;
        let found = self.text.as_bytes()[start + 2..]
            .windows(end.len())
            .position(|part| part == end.as_bytes());
        let next = found.map_or(self.text.len(), |found| start + 2 + found + end.len());
        self.is_words(start, next, next);
    }

    fn string(&mut self, quote: u8) {
        let start = self.at + 1;
        let mut at = start;
        while let Some(byte) = self
            .byte(at)
            .filter(|byte| *byte != quote && *byte != b'\n')
        {
            at += if byte == b'\\' { 2 } else { 1 };
        }
        let end = at.min(self.text.len());
        self.is_words(start, end, end + 1);
        self.last = self.at;
    }

    /// A text between backticks from its first sign or behind a `}`, up to its end or the next `${`.
    fn template(&mut self) {
        let start = self.at + 1;
        let mut at = start;
        let (end, next) = loop {
            match (self.byte(at), self.byte(at + 1)) {
                (None, _) => break (self.text.len(), self.text.len()),
                (Some(b'`'), _) => break (at, at + 1),
                (Some(b'$'), Some(b'{')) => {
                    self.inside.push(0);
                    break (at, at + 2);
                }
                (Some(b'\\'), _) => at += 2,
                _ => at += 1,
            }
        };
        self.is_words(start.min(end), end, next);
        self.last = next;
    }

    fn brace(&mut self, byte: u8) {
        match self.inside.last_mut() {
            Some(0) if byte == b'}' => {
                self.inside.pop();
                self.template();
            }
            Some(open) => {
                *open = if byte == b'{' { *open + 1 } else { *open - 1 };
                self.passes();
            }
            None => self.passes(),
        }
    }

    fn slash(&mut self) {
        match self.byte(self.at + 1) {
            Some(b'/') => self.to("\n"),
            Some(b'*') => self.to("*/"),
            _ if self.is_pattern() => self.pattern(),
            _ => self.passes(),
        }
    }

    /// Whether a slash here begins a pattern: behind a value it divides.
    fn is_pattern(&self) -> bool {
        let before = self.text.as_bytes()[..self.last].iter();
        let word = before
            .rev()
            .take_while(|byte| byte.is_ascii_alphanumeric() || matches!(**byte, b'_' | b'$'))
            .count();
        let start = self.last - word;
        if word > 0 {
            return BEFORE_PATTERN
                .iter()
                .any(|name| name.as_bytes() == &self.text.as_bytes()[start..self.last]);
        }
        let sign = self.last.checked_sub(1).and_then(|at| self.byte(at));
        sign.is_none_or(|sign| b"(,=:[!&|?{;+-*%~^<>".contains(&sign))
    }

    fn pattern(&mut self) {
        let start = self.at + 1;
        let (mut at, mut is_set) = (start, false);
        loop {
            match self.byte(at) {
                Some(b'\\') => at += 1,
                Some(b'[') => is_set = true,
                Some(b']') => is_set = false,
                Some(b'/') if !is_set => break,
                // It was none.
                None | Some(b'\n') => return self.passes(),
                _ => {}
            }
            at += 1;
        }
        self.is_words(start, at, at + 1);
        self.last = self.at;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The text with a dot for each sign that is words.
    fn shows(words: &Words, text: &str) -> String {
        let shown = text.char_indices();
        shown
            .map(|(at, sign)| if words.has(at) { '.' } else { sign })
            .collect()
    }

    #[test]
    fn strings_comments_and_patterns_of_a_script_are_words() {
        for (script, shown) in [
            ("a('b')/2/'c'", "a('.')/2/'.'"),
            (r#"a = "b\"c'd""#, r#"a = "......""#),
            ("a='b\nc'd", "a='.\nc'."),
            ("a // b\nc", "a .....c"),
            ("a /* b\n */ c", "a ........ c"),
            ("a /* b", "a ...."),
            ("a = /'[/]\\//.b", "a = /....../.b"),
            ("return /'/", "return /./"),
            ("a / b / c", "a / b / c"),
            ("(a) / 'b'", "(a) / '.'"),
            ("x = /a\n'b'", "x = /a\n'.'"),
            ("`a ${b({c: `d`})} e` f", "`..${b({c: `.`})}..` f"),
            ("`a\\`b` + c", "`....` + c"),
            ("`a", "`."),
            ("'é' + é", "'.' + é"),
            ("'a\\", "'.."),
            ("}{", "}{"),
        ] {
            let words = Words::of_script(script);
            assert_eq!(shows(&words, script), shown, "{script}");
        }
    }

    #[test]
    fn strings_and_comments_of_a_style_are_words() {
        for (style, shown) in [
            ("a{b:url(//c/d)}/* e */", "a{b:url(//c/d)}......."),
            ("a{b:url('c')}", "a{b:url('.')}"),
            ("a/**/b", "a....b"),
        ] {
            let words = Words::of_style(style);
            assert_eq!(shows(&words, style), shown, "{style}");
        }
    }
}
