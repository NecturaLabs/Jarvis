//! What TOML 1.0 refuses and the parser here takes, which reads TOML 1.1. Python reads 1.0, and a
//! file that is right for one of them only would start a service that answers for other settings.

use toml_edit::{Datetime, DocumentMut, Formatted, visit::Visit};
use toml_parser::{Source, lexer::TokenKind};

/// What a file holds that Python refuses, and where it starts. A date has no place.
pub fn refuses(text: &str, file: &DocumentMut) -> Option<(&'static str, Option<usize>)> {
    if text.starts_with('\u{feff}') {
        return Some(("a byte order mark", Some(0)));
    }
    let mut dates = Dates { are_wrong: false };
    dates.visit_document(file);
    if dates.are_wrong {
        return Some(("a time or date that TOML 1.0 has not", None));
    }
    // What is open around a token: an inline table, or a list, which may go over lines.
    let mut open = Vec::new();
    let mut after_comma = false;
    for token in Source::new(text).lex() {
        let at = Some(token.span().start());
        let in_table = open.last() == Some(&TokenKind::LeftCurlyBracket);
        match token.kind() {
            TokenKind::Newline | TokenKind::Comment if in_table => {
                return Some(("an inline table over several lines", at));
            }
            TokenKind::RightCurlyBracket if after_comma => {
                return Some(("a comma at the end of an inline table", at));
            }
            TokenKind::BasicString | TokenKind::MlBasicString => {
                let written = &text[token.span().start()..token.span().end()];
                if has_newer_escape(written) {
                    return Some((r"`\e` or `\x` in a string", at));
                }
            }
            kind @ (TokenKind::LeftCurlyBracket | TokenKind::LeftSquareBracket) => open.push(kind),
            TokenKind::RightCurlyBracket | TokenKind::RightSquareBracket => _ = open.pop(),
            _ => {}
        }
        if token.kind() != TokenKind::Whitespace {
            after_comma = token.kind() == TokenKind::Comma;
        }
    }
    None
}

/// Whether a string has an escape of TOML 1.1, as it is written in the file.
fn has_newer_escape(written: &str) -> bool {
    let mut letters = written.chars();
    while let Some(letter) = letters.next() {
        if letter == '\\' && matches!(letters.next(), Some('e' | 'x')) {
            return true;
        }
    }
    false
}

struct Dates {
    are_wrong: bool,
}

impl<'file> Visit<'file> for Dates {
    fn visit_datetime(&mut self, date: &'file Formatted<Datetime>) {
        let Datetime { date, time, .. } = date.value();
        // Python has no year 0 and no 60th second.
        self.are_wrong |= date.is_some_and(|date| date.year == 0)
            || time.is_some_and(|time| time.second.is_none_or(|second| second > 59));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn is_refused(text: &str) -> bool {
        let file = text.parse().unwrap_or_default();
        refuses(text, &file).is_some()
    }

    #[test]
    fn what_both_read_is_left_alone() {
        for text in [
            "a = {b = [\n1,\n], c = {}, d = {e = 1}}\nf = [\n{g = 1},\n]\n",
            r#"a = "\\x41 \\e \u001b \" \t""#,
            r"a = '\x41 \e' # {\e",
            "a = '''\n\\e'''\n[b.c]\nd = 1\n[[e]]\n",
            "a = \"\"\"\n{ \\\n  }\"\"\"\nb = 07:32:59.5\nc = 0001-01-01\n",
            "a = 1979-05-27T07:32:00-07:00\n",
            "",
        ] {
            assert!(
                text.is_empty() || text.parse::<DocumentMut>().is_ok(),
                "{text}"
            );
            assert!(!is_refused(text), "{text}");
        }
    }
}
