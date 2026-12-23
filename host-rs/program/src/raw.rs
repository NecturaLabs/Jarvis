//! One line of JSON, such as a transcript's or an editor's, read as Python's `json.loads` reads it.
//!
//! A line may be a program's that is not Jarvis's, so all of it is checked first, with no call into
//! itself for what is nested. Values are then read where they lie, and only those that are asked for.

use crate::pyjson::{quoted, repr as number};

/// More lists and objects in one another make a line unreadable. Python gives up near here, too.
const DEEPEST: usize = 50_000;
/// Python reads no whole number with more digits.
const MOST_DIGITS: usize = 4300;
/// Stands for half a character, which Python can hold and Rust cannot. Like it, this has no case, is no
/// space and cannot be printed.
const HALF: char = '\u{fdd0}';

/// A value as it is written in a line that was checked.
#[derive(Clone, Copy)]
pub struct Raw<'a>(&'a str);

impl<'a> Raw<'a> {
    /// The value a whole line holds, or `None` when Python could not read it.
    pub fn line(line: &'a str) -> Option<Self> {
        let bytes = line.as_bytes();
        let start = blank(bytes, 0);
        let end = value(bytes, start)?;
        (blank(bytes, end) == bytes.len()).then(|| Self(&line[start..end]))
    }

    /// The values of these names in an object: the last one of a name that is there more than once.
    pub fn get<const N: usize>(self, names: [&str; N]) -> [Option<Self>; N] {
        let mut found = [None; N];
        self.each(b'{', |key, value| {
            let at = key.and_then(|key| names.iter().position(|name| key.is(name)));
            if let Some(at) = at {
                found[at] = Some(value);
            }
        });
        found
    }

    /// The values in a list, or none when this is no list.
    pub fn items(self) -> Vec<Self> {
        let mut items = Vec::new();
        self.each(b'[', |_, value| items.push(value));
        items
    }

    fn each(self, opens: u8, mut found: impl FnMut(Option<Self>, Self)) {
        let bytes = self.0.as_bytes();
        if self.first() != opens {
            return;
        }
        let mut at = blank(bytes, 1);
        while !matches!(bytes.get(at), None | Some(b'}' | b']')) {
            let mut key = None;
            if opens == b'{' {
                let Some(end) = words(bytes, at) else { return };
                key = Some(Self(&self.0[at..end]));
                at = blank(bytes, blank(bytes, end) + 1); // past the colon
            }
            let Some(end) = value(bytes, at) else { return };
            found(key, Self(&self.0[at..end]));
            at = blank(bytes, end);
            if bytes.get(at) == Some(&b',') {
                at = blank(bytes, at + 1);
            }
        }
    }

    pub fn is_object(self) -> bool {
        self.first() == b'{'
    }

    pub fn is_list(self) -> bool {
        self.first() == b'['
    }

    /// The text it is, with U+FFFD for half a character, or `None` when it is something else.
    pub fn words(self) -> Option<String> {
        (self.first() == b'"').then(|| self.unescaped().replace(HALF, "\u{fffd}"))
    }

    /// The value as it is written.
    pub fn written(self) -> &'a str {
        self.0
    }

    fn first(self) -> u8 {
        self.0.as_bytes().first().copied().unwrap_or_default()
    }

    /// Whether it is this text.
    pub fn is(self, text: &str) -> bool {
        if self.first() != b'"' {
            return false;
        }
        let inner = &self.0[1..self.0.len() - 1];
        inner == text || inner.contains('\\') && self.unescaped() == text
    }

    /// `isinstance(value, int)`, which a yes or no is as well.
    pub fn is_whole(self) -> bool {
        match self.first() {
            b't' | b'f' => true,
            b'0'..=b'9' | b'-' => !self.is_float(),
            _ => false,
        }
    }

    fn is_float(self) -> bool {
        self.0.contains(['.', 'e', 'E', 'I'])
    }

    /// `bool(value)`.
    pub fn is_true(self) -> bool {
        match self.first() {
            b'"' => self.0.len() > 2,
            b'{' | b'[' => blank(self.0.as_bytes(), 1) + 1 < self.0.len(),
            b'n' | b'f' => false,
            b'0'..=b'9' | b'-' => !self.0.parse().is_ok_and(|number: f64| number == 0.0),
            _ => true,
        }
    }

    /// `str(value)`.
    pub fn text(self) -> String {
        match self.first() {
            b'"' => self.unescaped(),
            b'{' | b'[' => self.shown(),
            _ => self.scalar(),
        }
    }

    fn scalar(self) -> String {
        match self.0 {
            "true" => "True".into(),
            "false" => "False".into(),
            "null" => "None".into(),
            "-0" => "0".into(),
            "NaN" => "nan".into(),
            "Infinity" => "inf".into(),
            "-Infinity" => "-inf".into(),
            written if self.is_float() => number(written.parse().unwrap_or_default()),
            written => written.into(),
        }
    }

    /// `repr(value)` of a list or an object. A name that is there twice is shown twice.
    fn shown(self) -> String {
        let bytes = self.0.as_bytes();
        let (mut shown, mut at) = (String::new(), 0);
        while at < bytes.len() {
            let start = at;
            at += 1;
            match bytes[start] {
                b'"' => {
                    at = words(bytes, start).unwrap_or(bytes.len());
                    shown.push_str(&quoted(&Self(&self.0[start..at]).unescaped()));
                }
                bracket @ (b'{' | b'}' | b'[' | b']') => shown.push(bracket.into()),
                b',' => shown.push_str(", "),
                b':' => shown.push_str(": "),
                b' ' | b'\t' | b'\n' | b'\r' => {}
                _ => {
                    at = scalar(bytes, start).unwrap_or(bytes.len());
                    shown.push_str(&Self(&self.0[start..at]).scalar());
                }
            }
        }
        shown
    }

    fn unescaped(self) -> String {
        let mut rest = &self.0[1..self.0.len() - 1];
        let mut text = String::with_capacity(rest.len());
        while let Some((before, after)) = rest.split_once('\\') {
            text.push_str(before);
            let (escape, after) = after.split_at(1);
            rest = after;
            text.push(match escape {
                "b" => '\u{8}',
                "f" => '\u{c}',
                "n" => '\n',
                "r" => '\r',
                "t" => '\t',
                "u" => {
                    let first = unit(rest);
                    rest = &rest[4..];
                    let second = rest.strip_prefix("\\u").map(unit);
                    match (first, second) {
                        (0xd800..=0xdbff, Some(low @ 0xdc00..=0xdfff)) => {
                            rest = &rest[6..];
                            let both = 0x1_0000 + ((first - 0xd800) << 10) + (low - 0xdc00);
                            char::from_u32(both).unwrap_or(HALF)
                        }
                        _ => char::from_u32(first).unwrap_or(HALF),
                    }
                }
                itself => itself.chars().next().unwrap_or(HALF),
            });
        }
        text.push_str(rest);
        text
    }
}

/// The number that four digits after `\u` stand for.
fn unit(digits: &str) -> u32 {
    u32::from_str_radix(&digits[..4], 16).unwrap_or_default()
}

/// Where the next thing begins that is no blank.
fn blank(bytes: &[u8], mut at: usize) -> usize {
    while matches!(bytes.get(at), Some(b' ' | b'\t' | b'\n' | b'\r')) {
        at += 1;
    }
    at
}

/// Where the value that begins at `at` ends.
fn value(bytes: &[u8], mut at: usize) -> Option<usize> {
    let mut open = Vec::new(); // what is not closed yet: an object, or else a list
    loop {
        let first = *bytes.get(at)?;
        if matches!(first, b'{' | b'[') {
            if open.len() == DEEPEST {
                return None;
            }
            at = blank(bytes, at + 1);
            if *bytes.get(at)? != first + 2 {
                open.push(first == b'{');
                if first == b'{' {
                    at = name(bytes, at)?;
                }
                continue;
            }
            at += 1; // `}` and `]` are two after what they close
        } else if first == b'"' {
            at = words(bytes, at)?;
        } else {
            at = scalar(bytes, at)?;
        }
        loop {
            let Some(&is_object) = open.last() else {
                return Some(at);
            };
            at = blank(bytes, at);
            match (*bytes.get(at)?, is_object) {
                (b',', _) => {
                    at = blank(bytes, at + 1);
                    if is_object {
                        at = name(bytes, at)?;
                    }
                    break;
                }
                (b'}', true) | (b']', false) => {
                    open.pop();
                    at += 1;
                }
                _ => return None,
            }
        }
    }
}

/// Where the value begins whose name in an object is at `at`.
fn name(bytes: &[u8], at: usize) -> Option<usize> {
    let end = blank(bytes, words(bytes, at)?);
    (*bytes.get(end)? == b':').then(|| blank(bytes, end + 1))
}

/// Where the text that begins at `at` ends.
fn words(bytes: &[u8], at: usize) -> Option<usize> {
    if *bytes.get(at)? != b'"' {
        return None;
    }
    let mut at = at + 1;
    loop {
        at += plain_ones(&bytes[at..]);
        at += match bytes.get(at)? {
            b'"' => return Some(at + 1),
            b'\\' => match bytes.get(at + 1)? {
                b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => 2,
                b'u' if bytes.get(at + 2..at + 6)?.iter().all(u8::is_ascii_hexdigit) => 6,
                _ => return None,
            },
            0..=0x1f => return None,
            _ => 1,
        };
    }
}

/// How many bytes a text goes on without a quote, a backslash or a control character, or fewer when it
/// ends soon. It looks at eight at a time: nearly all of a transcript is such text, read several times.
fn plain_ones(bytes: &[u8]) -> usize {
    const ONES: u64 = u64::from_ne_bytes([1; 8]);
    const HIGH: u64 = ONES << 7;
    // The high bit of each byte that is less than `most`. A wrong one can only follow a right one.
    let below = |bytes: u64, most: u8| bytes.wrapping_sub(ONES * u64::from(most)) & !bytes & HIGH;
    let is = |bytes: u64, byte: u8| below(bytes ^ (ONES * u64::from(byte)), 1);
    let mut plain = 0;
    for eight in bytes.as_chunks::<8>().0 {
        let eight = u64::from_le_bytes(*eight);
        let found = below(eight, b' ') | is(eight, b'"') | is(eight, b'\\');
        if found != 0 {
            return plain + found.trailing_zeros() as usize / 8;
        }
        plain += 8;
    }
    plain
}

/// Where the number, the yes or no or the nothing that begins at `at` ends.
fn scalar(bytes: &[u8], at: usize) -> Option<usize> {
    let rest = &bytes[at..];
    let named = [
        &b"true"[..],
        b"false",
        b"null",
        b"NaN",
        b"Infinity",
        b"-Infinity",
    ];
    if let Some(word) = named.into_iter().find(|word| rest.starts_with(word)) {
        return Some(at + word.len());
    }
    let digits = |from: usize| {
        let rest = rest.get(from..).unwrap_or_default();
        rest.iter().take_while(|byte| byte.is_ascii_digit()).count()
    };
    let start = usize::from(rest.first() == Some(&b'-'));
    let whole = match rest.get(start)? {
        b'0' => 1,
        _ => digits(start),
    };
    if whole == 0 {
        return None;
    }
    let mut end = start + whole;
    if rest.get(end) == Some(&b'.') && digits(end + 1) > 0 {
        end += 1 + digits(end + 1);
    }
    if matches!(rest.get(end), Some(b'e' | b'E')) {
        let sign = usize::from(matches!(rest.get(end + 1), Some(b'+' | b'-')));
        let power = digits(end + 1 + sign);
        if power > 0 {
            end += 1 + sign + power;
        }
    }
    (end > start + whole || whole <= MOST_DIGITS).then_some(at + end)
}
