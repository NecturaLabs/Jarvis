//! What `search_files` looks for in a line: plain text, or a regular expression written for Python.
//!
//! The expression is read once from start to end. That finds what is wrong with it, refuses what could
//! take forever to check, and writes it anew for the engine here, which reads a few things otherwise.

use std::fmt::Write as _;

use fancy_regex::{Regex, RegexBuilder};

use crate::facts::{FILES, say};
use crate::failed::Failed;

/// Steps back that one line may take, which is less than half a second. Then it is passed over.
const STEPS: usize = 30_000_000;
/// Bytes that one expression may take once it is read.
const SIZE: usize = 64 << 20;
/// Python takes these four for one letter when capitals do not matter.
const I: &str = "iI\u{131}\u{130}";
/// Stand for the start or end of a word, and for the opposite, until the engine's form is known. No
/// such character is ever written as itself.
const EDGE: char = '\0';
const NO_EDGE: char = '\x01';
// What Python takes for a letter of a word. It is not what the engine does: a vowel sign, for one, is
// none, and `²` is one.
const WORD_EDGE: &str =
    r"(?-i:(?<=[\p{L}\p{N}_])(?![\p{L}\p{N}_])|(?<![\p{L}\p{N}_])(?=[\p{L}\p{N}_]))";
const WORD_NO_EDGE: &str =
    r"(?-i:(?<=[\p{L}\p{N}_])(?=[\p{L}\p{N}_])|(?<![\p{L}\p{N}_])(?![\p{L}\p{N}_]))";

/// A character that is a letter of a word for one of the two alone.
const DIFFERS: &str = r"[[\p{L}\p{N}_]--\w]|[\w--[\p{L}\p{N}_]]";

/// What finds a plain text.
pub fn plain(text: &str, fold: bool) -> Result<regex::Regex, Failed> {
    let mut written = String::with_capacity(text.len());
    for c in text.chars() {
        if fold && I.contains(c) {
            let _ = write!(written, "[{I}]");
        } else {
            written.push_str(&regex::escape(c.encode_utf8(&mut [0; 4])));
        }
    }
    let made = regex::RegexBuilder::new(&written)
        .case_insensitive(fold)
        .size_limit(SIZE)
        .build();
    made.map_err(|error| invalid(&error.to_string()))
}

/// What finds a regular expression.
pub struct Matcher {
    exact: Regex,
    /// The same for a line where words end where the engine says they do, and what finds the characters
    /// of any other line. The engine is much quicker with its own edges.
    quick: Option<(Regex, regex::Regex)>,
}

/// The line took longer to check than a line may.
#[derive(Debug)]
pub struct TooLong;

impl Matcher {
    pub fn new(pattern: &str, fold: bool) -> Result<Self, Failed> {
        let mut reader = Reader::new(pattern, fold);
        reader.read().map_err(|error| invalid(&error))?;
        let build = |pattern: &str| {
            let mut builder = RegexBuilder::new(pattern);
            builder.case_insensitive(fold).backtrack_limit(STEPS);
            let made = builder.delegate_size_limit(SIZE).build();
            made.map_err(|error| invalid(&error.to_string()))
        };
        let written = &reader.written;
        let exact = written
            .replace(EDGE, WORD_EDGE)
            .replace(NO_EDGE, WORD_NO_EDGE);
        let exact = build(&exact)?;
        let quick = || {
            let engines = build(&written.replace(EDGE, r"\b").replace(NO_EDGE, r"\B"))?;
            let differs = regex::Regex::new(DIFFERS);
            Ok((
                engines,
                differs.map_err(|error| invalid(&error.to_string()))?,
            ))
        };
        let edges = written.contains([EDGE, NO_EDGE]);
        let quick = edges.then(quick).transpose()?;
        if reader.nested {
            return Err(Failed::new(say("searched", "nested", &[])));
        }
        let most = FILES.limits.open_repeats;
        if reader.open > most {
            let most = most.to_string();
            return Err(Failed::new(say("searched", "repeats", &[("most", &most)])));
        }
        Ok(Self { exact, quick })
    }

    /// Where the first match in a line begins, in bytes.
    pub fn find(&self, line: &str) -> Result<Option<usize>, TooLong> {
        let quick = self.quick.as_ref();
        let quick = quick.filter(|(_, differs)| !differs.is_match(line));
        let found = quick.map_or(&self.exact, |(engines, _)| engines).find(line);
        found
            .map(|found| found.map(|found| found.start()))
            .map_err(|_| TooLong)
    }
}

fn invalid(why: &str) -> Failed {
    Failed::new(say("searched", "invalid", &[("why", why)]))
}

/// A group while it is read.
#[derive(Default)]
struct Group {
    /// Where its `(` is.
    at: usize,
    /// The first character of each alternative, or nothing for what is no plain character.
    starts: Vec<Option<char>>,
    /// It holds a repeat without an end, or with a far one.
    repeats: bool,
    begun: bool,
    /// Its number, if it keeps what it matched.
    number: Option<usize>,
    /// The branches it may still have, for one that depends on another group.
    branches: Option<usize>,
    /// What ends it in the pattern that is written.
    end: &'static str,
    flags: Flags,
}

#[derive(Clone, Copy, Default)]
struct Flags {
    fold: bool,
    ascii: bool,
    /// Spaces and comments say nothing.
    spaced: bool,
}

impl Group {
    /// Notes how an alternative starts.
    fn note(&mut self, start: Option<char>) {
        if !self.begun {
            self.starts.push(start);
            self.begun = true;
        }
    }

    /// Whether two alternatives can start alike. An empty one always can.
    fn overlaps(&self) -> bool {
        let fold =
            |start: &Option<char>| start.map(|c| crate::names::folded(c.encode_utf8(&mut [0; 4])));
        let mut starts: Vec<_> = self.starts.iter().map(fold).collect();
        if starts.len() < 2 {
            return false;
        }
        let any = starts.contains(&None);
        let all = starts.len();
        starts.sort();
        starts.dedup();
        any || starts.len() < all
    }
}

/// What was read last, which decides whether a repeat may follow.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Last {
    Nothing,
    Item,
    Repeat,
}

struct Reader {
    pattern: Vec<char>,
    at: usize,
    written: String,
    groups: Vec<Group>,
    closed: Option<Group>,
    last: Last,
    open: usize,
    nested: bool,
    /// How many groups keep what they matched, and the names of some with their number.
    kept: usize,
    names: Vec<(String, usize)>,
    /// The numbers of groups that conditions name, and where.
    asked: Vec<(usize, usize)>,
}

type Read<T> = Result<T, String>;

impl Reader {
    fn new(pattern: &str, fold: bool) -> Self {
        let flags = Flags {
            fold,
            ..Flags::default()
        };
        Self {
            pattern: pattern.chars().collect(),
            at: 0,
            written: String::with_capacity(pattern.len() + 16),
            groups: vec![Group {
                flags,
                ..Group::default()
            }],
            closed: None,
            last: Last::Nothing,
            open: 0,
            nested: false,
            kept: 0,
            names: Vec::new(),
            asked: Vec::new(),
        }
    }

    fn flags(&self) -> Flags {
        self.groups
            .last()
            .map(|group| group.flags)
            .unwrap_or_default()
    }

    /// The next character, or two when it is a backslash, as Python quotes it.
    fn token(&self) -> String {
        let length = 1 + usize::from(self.peek(0) == Some('\\'));
        self.pattern[self.at..].iter().take(length).collect()
    }

    fn peek(&self, ahead: usize) -> Option<char> {
        self.pattern.get(self.at + ahead).copied()
    }

    fn starts(&self, with: &str) -> bool {
        with.chars()
            .enumerate()
            .all(|(at, c)| self.peek(at) == Some(c))
    }

    fn group(&mut self) -> &mut Group {
        self.groups.last_mut().expect("the outermost group stays")
    }

    fn read(&mut self) -> Read<()> {
        while let Some(c) = self.peek(0) {
            let from = self.at;
            if self.flags().spaced && self.nothing_said(c) {
                continue;
            }
            if let Some((low, high)) = self.repeat(c)? {
                self.repeated(c, from, low, high)?;
                continue;
            }
            match c {
                '|' => {
                    self.group().note(None);
                    self.group().begun = false;
                    if let Some(branches) = &mut self.group().branches {
                        if *branches == 0 {
                            let words = "conditional backref with more than two branches";
                            return Err(format!("{words} at position {from}"));
                        }
                        *branches -= 1;
                    }
                    self.item("|", Last::Nothing);
                }
                ')' => {
                    if self.groups.len() == 1 {
                        return Err(format!("unbalanced parenthesis at position {from}"));
                    }
                    let mut done = self.groups.pop().unwrap_or_default();
                    done.note(None);
                    self.group().repeats |= done.repeats;
                    self.item(done.end, Last::Item);
                    self.closed = Some(done);
                }
                '(' if self.starts("(?#") => self.comment()?,
                '(' => {
                    self.closed = None;
                    self.opening()?;
                }
                '[' => {
                    self.group().note(None);
                    self.closed = None;
                    self.class()?;
                    self.last = Last::Item;
                }
                '\\' => {
                    self.group().note(None);
                    self.closed = None;
                    let place = matches!(self.peek(1), Some('b' | 'B' | 'A' | 'Z' | 'z'));
                    self.escape(false)?;
                    self.last = if place { Last::Nothing } else { Last::Item };
                }
                '.' => self.plain(None, "."),
                '^' => self.anchor("^"),
                '$' => self.anchor("$"),
                '{' | '}' | ']' => {
                    let written = format!("\\{c}");
                    self.plain(Some(c), &written);
                }
                c => {
                    self.group().note(Some(c));
                    self.closed = None;
                    self.itself(c, false);
                    self.last = Last::Item;
                    self.at += 1;
                }
            }
        }
        match self.groups.last() {
            Some(open) if self.groups.len() > 1 => Err(format!(
                "missing ), unterminated subpattern at position {}",
                open.at
            )),
            _ => match self.asked.iter().find(|(number, _)| *number > self.kept) {
                Some((number, at)) => {
                    Err(format!("invalid group reference {number} at position {at}"))
                }
                None => Ok(()),
            },
        }
    }

    /// Passes over a comment. What stands before it may still be repeated.
    fn comment(&mut self) -> Read<()> {
        let Some(past) = self.past(')') else {
            let words = "missing ), unterminated comment";
            return Err(format!("{words} at position {}", self.at));
        };
        self.at = past;
        Ok(())
    }

    /// The place after the next `end`. One behind a backslash ends nothing.
    fn past(&self, end: char) -> Option<usize> {
        let mut at = self.at;
        while *self.pattern.get(at)? != end {
            at += if self.pattern[at] == '\\' { 2 } else { 1 };
        }
        Some(at + 1)
    }

    /// Passes over a space or a comment, where they say nothing.
    fn nothing_said(&mut self, c: char) -> bool {
        if c == '#' {
            self.at = self.past('\n').unwrap_or_else(|| {
                // One backslash without a character behind it is left for the reader to refuse.
                let slashes = self.pattern.iter().rev().take_while(|c| **c == '\\');
                self.pattern.len() - slashes.count() % 2
            });
        } else if matches!(c, ' ' | '\t' | '\n' | '\r' | '\x0b' | '\x0c') {
            self.at += 1;
        } else {
            return false;
        }
        true
    }

    fn item(&mut self, written: &str, last: Last) {
        self.written.push_str(written);
        self.closed = None;
        self.last = last;
        self.at += 1;
    }

    fn plain(&mut self, start: Option<char>, written: &str) {
        self.group().note(start);
        self.item(written, Last::Item);
    }

    /// The start or end of a line, which nothing repeats.
    fn anchor(&mut self, written: &str) {
        self.group().note(None);
        self.item(written, Last::Nothing);
    }

    /// Reads a repeat, if there is one here: how often at least and at most, without a word for no end.
    /// What only looks like one, such as `{a}`, is plain text.
    fn repeat(&mut self, c: char) -> Read<Option<(u64, Option<u64>)>> {
        let bounds = match c {
            '*' => (0, None),
            '+' => (1, None),
            '?' => (0, Some(1)),
            '{' => {
                let rest = &self.pattern[self.at + 1..];
                let Some(end) = rest.iter().position(|c| *c == '}') else {
                    return Ok(None);
                };
                let inside: String = rest[..end].iter().collect();
                let (low, high) = inside.split_once(',').unwrap_or((&inside, &inside));
                let digits = |text: &str| text.bytes().all(|byte| byte.is_ascii_digit());
                if inside.is_empty() || !digits(low) || !digits(high) {
                    return Ok(None);
                }
                let number = |text: &str| match text.parse() {
                    Ok(number) if number < u64::from(u32::MAX) => Ok(Some(number)),
                    _ if text.is_empty() => Ok(None),
                    _ => Err("the repetition number is too large".to_owned()),
                };
                let bounds = (number(low)?.unwrap_or(0), number(high)?);
                self.at += end + 1;
                bounds
            }
            _ => return Ok(None),
        };
        self.at += 1;
        Ok(Some(bounds))
    }

    fn repeated(&mut self, c: char, from: usize, low: u64, high: Option<u64>) -> Read<()> {
        if high.is_some_and(|high| high < low) {
            let at = from + 1;
            return Err(format!(
                "min repeat greater than max repeat at position {at}"
            ));
        }
        match self.last {
            Last::Nothing => return Err(format!("nothing to repeat at position {from}")),
            Last::Repeat => return Err(format!("multiple repeat at position {from}")),
            Last::Item => {}
        }
        if c == '{' {
            let _ = match high {
                Some(high) => write!(self.written, "{{{low},{high}}}"),
                None => write!(self.written, "{{{low},}}"),
            };
        } else {
            self.written.push(c);
        }
        if let Some(how @ ('?' | '+')) = self.peek(0) {
            self.written.push(how);
            self.at += 1;
        }
        if high.is_none_or(|high| high > FILES.limits.wide_repeat) {
            self.open += 1;
            let closed = self.closed.as_ref();
            self.nested |= closed.is_some_and(|closed| closed.repeats || closed.overlaps());
            self.group().repeats = true;
        }
        self.closed = None;
        self.last = Last::Repeat;
        Ok(())
    }

    /// Reads what begins with `(`.
    fn opening(&mut self) -> Read<()> {
        let from = self.at;
        let mut group = Group {
            at: from,
            end: ")",
            flags: self.flags(),
            ..Group::default()
        };
        if self.peek(1) != Some('?') {
            self.at += 1;
            self.written.push('(');
            self.kept += 1;
            group.number = Some(self.kept);
        } else if self.starts("(?P<") {
            self.at += 4;
            let at = self.at;
            let name = self.name('>')?;
            self.kept += 1;
            let number = self.kept;
            if let Some(was) = self.number(&name) {
                let words = format!("redefinition of group name '{name}' as group {number}");
                return Err(format!("{words}; was group {was} at position {at}"));
            }
            let _ = write!(self.written, "(?P<{name}>");
            self.names.push((name, number));
            group.number = Some(number);
        } else if self.starts("(?P=") {
            self.group().note(None);
            self.at += 4;
            let at = self.at;
            let name = self.name(')')?;
            let number = self.known(&name, at)?;
            self.last = Last::Item;
            return self.back_to(number, at);
        } else if self.starts("(?(") {
            self.at += 3;
            let at = self.at;
            let rest = &self.pattern[at..];
            let digits = rest.iter().take_while(|c| c.is_ascii_digit()).count();
            let number = if digits > 0 && rest.get(digits) == Some(&')') {
                self.at += digits + 1;
                let number: String = rest[..digits].iter().collect();
                let number = number.parse().unwrap_or(usize::MAX);
                if number == 0 {
                    return Err(format!("bad group number at position {at}"));
                }
                self.asked.push((number, at));
                number
            } else {
                let name = self.name(')')?;
                self.known(&name, at)?
            };
            let _ = write!(self.written, "(?({number})");
            group.branches = Some(1);
        } else if let Some(kind) = ["(?=", "(?!", "(?<=", "(?<!"]
            .into_iter()
            .find(|kind| self.starts(kind))
        {
            self.at += kind.len();
            // In a group of its own it may be repeated, as in Python.
            let _ = write!(self.written, "(?>{kind}");
            group.end = "))";
        } else if let Some(kind) = ["(?:", "(?>"].into_iter().find(|kind| self.starts(kind)) {
            self.at += kind.len();
            self.written.push_str(kind);
        } else {
            self.at += 2;
            let Some(flags) = self.new_flags(from)? else {
                return Ok(()); // for all of the pattern
            };
            group.flags = flags;
        }
        self.group().note(None);
        self.groups.push(group);
        self.last = Last::Nothing;
        Ok(())
    }

    /// The number of the group with this name.
    fn number(&self, name: &str) -> Option<usize> {
        let found = self.names.iter().find(|(known, _)| known == name);
        found.map(|(_, number)| *number)
    }

    fn known(&self, name: &str, at: usize) -> Read<usize> {
        let unknown = || format!("unknown group name '{name}' at position {at}");
        self.number(name).ok_or_else(unknown)
    }

    /// Writes that the text of an earlier group comes again.
    fn back_to(&mut self, number: usize, at: usize) -> Read<()> {
        if self.groups.iter().any(|group| group.number == Some(number)) {
            return Err(format!("cannot refer to an open group at position {at}"));
        }
        // Digits that follow are no part of the number.
        let _ = write!(self.written, "(?:\\{number})");
        Ok(())
    }

    fn name(&mut self, end: char) -> Read<String> {
        let at = self.at;
        let rest = &self.pattern[at..];
        let length = rest.iter().position(|c| *c == end);
        let name: String = rest.iter().take(length.unwrap_or(rest.len())).collect();
        if name.is_empty() {
            return Err(format!("missing group name at position {at}"));
        }
        let Some(length) = length else {
            return Err(format!("missing {end}, unterminated name at position {at}"));
        };
        let letter = |c: char| c.is_alphanumeric() || c == '_';
        if name.starts_with(char::is_numeric) || !name.chars().all(letter) {
            let quoted = name.replace('\\', "\\\\");
            return Err(format!(
                "bad character in group name '{quoted}' at position {at}"
            ));
        }
        self.at += length + 1;
        Ok(name)
    }

    /// Reads the flags of `(?i)` or `(?i:`, from the first of them. A group with flags of its own is
    /// opened and its flags given back. Those for all of the pattern are only noted.
    fn new_flags(&mut self, from: usize) -> Read<Option<Flags>> {
        let said = |words: &str, at: usize| Err(format!("{words} at position {at}"));
        if !matches!(
            self.peek(0),
            Some('a' | 'i' | 'L' | 'm' | 's' | 'u' | 'x' | '-')
        ) {
            let mut kind = self.token();
            if matches!(self.peek(0), Some('P' | '<')) {
                self.at += 1;
                let next = self.token();
                kind = if next.is_empty() { next } else { kind + &next };
            }
            if kind.is_empty() {
                return said("unexpected end of pattern", self.pattern.len());
            }
            return said(&format!("unknown extension ?{kind}"), from + 1);
        }
        let mut flags = self.flags();
        let (mut on, mut off, mut turned) = (String::new(), String::new(), false);
        let end = loop {
            let at = self.at;
            let expected = match (turned, off.is_empty()) {
                (false, _) => "missing -, : or )",
                (true, true) => "missing flag",
                (true, false) => "missing :",
            };
            let Some(c) = self.peek(0) else {
                return said(expected, at);
            };
            self.at += 1;
            match c {
                'L' if !turned => {
                    let words = "bad inline flags: cannot use 'L' flag with a str pattern";
                    return said(words, at + 1);
                }
                'a' | 'u' | 'L' if turned => {
                    let words = "bad inline flags: cannot turn off flags 'a', 'u' and 'L'";
                    return said(words, at + 1);
                }
                'a' | 'u' if on.contains(if c == 'a' { 'u' } else { 'a' }) => {
                    let words = "bad inline flags: flags 'a', 'u' and 'L' are incompatible";
                    return said(words, at + 1);
                }
                'a' | 'u' | 'i' | 'm' | 's' | 'x' => {
                    if turned { &mut off } else { &mut on }.push(c);
                    match c {
                        'a' | 'u' => flags.ascii = c == 'a',
                        'i' => flags.fold = !turned,
                        'x' => flags.spaced = !turned,
                        _ => {}
                    }
                }
                '-' if !turned => turned = true,
                ')' if !turned => break ')',
                ':' if !turned || !off.is_empty() => break ':',
                c if c.is_alphabetic() => return said("unknown flag", at),
                _ => return said(expected, at),
            }
        };
        if off.contains(|c| on.contains(c)) {
            let words = "bad inline flags: flag turned on and off";
            return said(words, self.at - 1);
        }
        let ours = |c: &char| matches!(c, 'i' | 'm' | 's');
        let mut written: String = on.chars().filter(ours).collect();
        if off.contains(['i', 'm', 's']) {
            written.push('-');
            written.extend(off.chars().filter(ours));
        }
        if end == ':' {
            let _ = write!(self.written, "(?{written}:");
            return Ok(Some(flags));
        }
        if self.groups.len() > 1 || self.group().begun || !self.group().starts.is_empty() {
            return said("global flags not at the start of the expression", from);
        }
        self.group().flags = flags;
        if !written.is_empty() {
            let _ = write!(self.written, "(?{written})");
        }
        Ok(None)
    }

    /// Writes one character so that it means itself, wherever it stands.
    fn itself(&mut self, c: char, in_class: bool) {
        if self.flags().fold && I.contains(c) {
            let _ = match in_class {
                true => write!(self.written, "{I}"),
                false => write!(self.written, "[{I}]"),
            };
        } else if c.is_alphanumeric() {
            self.written.push(c);
        } else {
            let _ = write!(self.written, "\\x{{{:X}}}", u32::from(c));
        }
    }

    /// Writes a class such as `\w`, with what Python takes for a letter, a digit or a space.
    fn kind(&mut self, c: char, in_class: bool) {
        let what = match (c.to_ascii_lowercase(), self.flags().ascii) {
            ('d', false) => r"\p{Nd}",
            ('d', true) => "0-9",
            ('s', false) => r"\s\x1c-\x1f",
            ('s', true) => r" \t-\r",
            (_, false) => r"\p{L}\p{N}_",
            (_, true) => "A-Za-z0-9_",
        };
        let not = if c.is_ascii_uppercase() { "^" } else { "" };
        let _ = match in_class {
            true => write!(self.written, "[{not}{what}]"),
            false => write!(self.written, "(?-i:[{not}{what}])"),
        };
    }

    /// Reads what begins with a backslash. The character it stands for is given back, or nothing for a
    /// class, a place or an earlier group.
    fn escape(&mut self, in_class: bool) -> Read<Option<char>> {
        let from = self.at;
        let Some(c) = self.peek(1) else {
            return Err(format!("bad escape (end of pattern) at position {from}"));
        };
        self.at += 2;
        let stands = match c {
            'd' | 'D' | 's' | 'S' | 'w' | 'W' => {
                self.kind(c, in_class);
                return Ok(None);
            }
            'b' | 'B' if !in_class && self.flags().ascii => {
                let edge = if c == 'b' { WORD_EDGE } else { WORD_NO_EDGE };
                let edge = edge.replace(r"\p{L}\p{N}", "A-Za-z0-9");
                self.written.push_str(&edge);
                return Ok(None);
            }
            'b' | 'B' if !in_class => {
                self.written.push(if c == 'b' { EDGE } else { NO_EDGE });
                return Ok(None);
            }
            'A' if !in_class => {
                self.written.push_str("\\A");
                return Ok(None);
            }
            'Z' | 'z' if !in_class => {
                self.written.push_str("\\z");
                return Ok(None);
            }
            'a' => '\x07',
            'b' => '\x08',
            'f' => '\x0c',
            'n' => '\n',
            'r' => '\r',
            't' => '\t',
            'v' => '\x0b',
            'x' => self.digits(from, 2)?,
            'u' => self.digits(from, 4)?,
            'U' => self.digits(from, 8)?,
            '0' => self.octal(c, from)?,
            '1'..='7' if in_class => self.octal(c, from)?,
            '8' | '9' if in_class => return Err(format!("bad escape \\{c} at position {from}")),
            '1'..='9' => return self.earlier(c, from).map(|()| None),
            c if c.is_ascii_alphabetic() => {
                return Err(format!("bad escape \\{c} at position {from}"));
            }
            c => c,
        };
        if !in_class {
            self.itself(stands, false);
        }
        Ok(Some(stands))
    }

    fn digits(&mut self, from: usize, count: usize) -> Read<char> {
        let text: String = self.pattern[self.at..]
            .iter()
            .take(count)
            .take_while(|c| c.is_ascii_hexdigit())
            .collect();
        let value = u32::from_str_radix(&text, 16).ok().and_then(char::from_u32);
        match value {
            Some(value) if text.len() == count => {
                self.at += count;
                Ok(value)
            }
            _ => {
                let kind = self.pattern[from + 1];
                Err(format!(
                    "incomplete escape \\{kind}{text} at position {from}"
                ))
            }
        }
    }

    /// Reads up to two more octal digits.
    fn octal(&mut self, first: char, from: usize) -> Read<char> {
        let mut text = String::from(first);
        while let Some(digit @ '0'..='7') = self.peek(0).filter(|_| text.len() < 3) {
            text.push(digit);
            self.at += 1;
        }
        let value = u32::from_str_radix(&text, 8).unwrap_or_default();
        if value > 0o377 {
            let words = format!("octal escape value \\{text} outside of range 0-0o377");
            return Err(format!("{words} at position {from}"));
        }
        Ok(char::from_u32(value).unwrap_or_default())
    }

    /// Reads the number of an earlier group, or three octal digits.
    fn earlier(&mut self, first: char, from: usize) -> Read<()> {
        let octal = |c: Option<char>| matches!(c, Some('0'..='7'));
        if octal(Some(first)) && octal(self.peek(0)) && octal(self.peek(1)) {
            let stands = self.octal(first, from)?;
            self.itself(stands, false);
            return Ok(());
        }
        let mut number = first.to_digit(10).unwrap_or_default() as usize;
        if let Some(second) = self.peek(0).and_then(|c| c.to_digit(10)) {
            self.at += 1;
            number = number * 10 + second as usize;
        }
        if number > self.kept {
            let at = from + 1;
            return Err(format!("invalid group reference {number} at position {at}"));
        }
        self.back_to(number, from)
    }

    /// Reads a set such as `[^a-z]`. What means something else in a set here is written by its number.
    fn class(&mut self) -> Read<()> {
        let from = self.at;
        let open = || format!("unterminated character set at position {from}");
        self.at += 1;
        self.written.push('[');
        if self.peek(0) == Some('^') {
            self.at += 1;
            self.written.push('^');
        }
        let first = self.at;
        loop {
            let at = self.at;
            let c = self.peek(0).ok_or_else(open)?;
            if c == ']' && at > first {
                break;
            }
            let this = self.token();
            let low = self.member()?;
            let ranged = self.peek(0) == Some('-') && self.peek(1) != Some(']');
            if !ranged {
                if let Some(low) = low {
                    self.itself(low, true);
                }
                continue;
            }
            self.at += 1;
            self.peek(0).ok_or_else(open)?;
            let that = self.token();
            let high = self.member()?;
            let (Some(low), Some(high)) = (low, high) else {
                return Err(self.no_range(&this, &that));
            };
            if low > high {
                return Err(self.no_range(&this, &that));
            }
            let _ = write!(self.written, "\\x{{{:X}}}-", u32::from(low));
            let _ = write!(self.written, "\\x{{{:X}}}", u32::from(high));
            if self.flags().fold && I.chars().any(|i| (low..=high).contains(&i)) {
                self.written.push_str(I);
            }
        }
        self.at += 1;
        self.written.push(']');
        Ok(())
    }

    fn no_range(&self, this: &str, that: &str) -> String {
        let length = this.chars().count() + 1 + that.chars().count();
        let at = self.at - length;
        format!("bad character range {this}-{that} at position {at}")
    }

    /// One member of a set: a character, or a class such as `\d`, which is written at once.
    fn member(&mut self) -> Read<Option<char>> {
        match self.peek(0) {
            Some('\\') => self.escape(true),
            c => {
                self.at += 1;
                Ok(c)
            }
        }
    }
}
