//! Lines of JSON, in and out.

use std::io::{self, BufRead, BufReader, Read, Write};

use jarvis_program::pyjson::compact;
use serde_json::{Value, json};

/// Characters of UTF-8 take no more bytes.
const WIDEST: usize = 4;

pub enum Line {
    Words(String),
    /// Longer than may be. It was read to its end and dropped.
    TooLong,
}

/// Reads one line after another, none of them longer than so many characters.
pub struct Lines<R> {
    source: BufReader<R>,
    most: usize,
}

impl<R: Read> Lines<R> {
    pub fn new(source: R, most: usize) -> Self {
        Self {
            source: BufReader::with_capacity(1 << 16, source),
            most,
        }
    }

    /// The next one, or `None` at the end. What is no UTF-8 becomes U+FFFD.
    pub fn next(&mut self) -> io::Result<Option<Line>> {
        let mut line = Vec::new();
        let most = (self.most + 1) * WIDEST;
        let read = Read::by_ref(&mut self.source)
            .take(most as u64)
            .read_until(b'\n', &mut line)?;
        if read == 0 {
            return Ok(None);
        }
        let is_whole = line.pop_if(|last| *last == b'\n').is_some();
        if !is_whole && read == most {
            self.source.skip_until(b'\n')?;
            return Ok(Some(Line::TooLong));
        }
        let words = String::from_utf8(line)
            .unwrap_or_else(|error| String::from_utf8_lossy(error.as_bytes()).into_owned());
        let is_long = words.len() > self.most && words.chars().count() > self.most;
        Ok(Some(if is_long {
            Line::TooLong
        } else {
            Line::Words(words)
        }))
    }
}

/// A request's ID, as the app wrote it.
#[derive(Clone, Debug)]
pub struct Id(pub String);

impl Id {
    /// Of a line that has none that can be read.
    pub fn none() -> Self {
        Self("null".into())
    }
}

/// Where the lines go. Whoever has it writes alone.
pub struct Out(Box<dyn Write + Send>);

impl Out {
    pub fn new(out: impl Write + Send + 'static) -> Self {
        Self(Box::new(out))
    }

    fn line(&mut self, rest: &str) -> io::Result<()> {
        let line = format!("{{\"jsonrpc\":\"2.0\",{rest}}}\n");
        self.0.write_all(line.as_bytes())?;
        self.0.flush()
    }

    pub fn result(&mut self, id: &Id, result: &Value) -> io::Result<()> {
        self.line(&format!("\"id\":{},\"result\":{}", id.0, compact(result)))
    }

    pub fn error(&mut self, id: &Id, code: i32, words: &str) -> io::Result<()> {
        let error = compact(&json!({"code": code, "message": words}));
        self.line(&format!("\"id\":{},\"error\":{error}", id.0))
    }

    pub fn update(&mut self, session: &str, update: &Value) -> io::Result<()> {
        let about = compact(&json!({"sessionId": session, "update": update}));
        self.line(&format!("\"method\":\"session/update\",\"params\":{about}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Gives a few bytes at a time.
    struct Slowly<'a>(&'a [u8], usize);

    impl Read for Slowly<'_> {
        fn read(&mut self, into: &mut [u8]) -> io::Result<usize> {
            let many = self.1.min(into.len()).min(self.0.len());
            let (now, rest) = self.0.split_at(many);
            into[..many].copy_from_slice(now);
            self.0 = rest;
            Ok(many)
        }
    }

    #[test]
    fn a_line_has_so_many_characters_whatever_their_bytes() {
        let source =
            "five5\nsixsix\n🙂🙂🙂🙂🙂\n🙂🙂🙂🙂🙂🙂\n\nthis one is far too long, 🙂 and more\nend";
        for many in 1..30 {
            let mut lines = Lines::new(Slowly(source.as_bytes(), many), 5);
            let mut found = Vec::new();
            while let Some(line) = lines.next().unwrap() {
                found.push(match line {
                    Line::Words(words) => words,
                    Line::TooLong => "-".into(),
                });
            }
            assert_eq!(found, ["five5", "-", "🙂🙂🙂🙂🙂", "-", "", "-", "end"]);
        }
    }

    #[test]
    fn a_line_of_the_longest_bytes_keeps_the_next_one() {
        // Whether the limit in bytes ends a line, its break, or neither.
        for length in 18..30 {
            let source = "x".repeat(length) + "\nnext\n";
            let mut lines = Lines::new(source.as_bytes(), 5);
            assert!(matches!(lines.next().unwrap(), Some(Line::TooLong)));
            assert!(matches!(lines.next().unwrap(), Some(Line::Words(words)) if words == "next"));
            assert!(lines.next().unwrap().is_none());
        }
    }

    #[test]
    fn what_is_no_text_is_marked() {
        let mut lines = Lines::new(&b"a\xffb\n"[..], 5);
        let line = lines.next().unwrap();
        assert!(matches!(line, Some(Line::Words(words)) if words == "a\u{fffd}b"));
    }
}
