//! The start tags of a page, read as Python's `html.parser` reads them, with their places in it.
//!
//! Both servers must find the same parts of the same page, an odd one included, so this follows that
//! parser and not the way browsers mend what is broken.

use std::{
    borrow::Cow,
    collections::{HashMap, HashSet},
    sync::LazyLock,
};

use pulldown_cmark::{Event, Parser};

/// What follows these up to their own end tag is no markup.
const RAW: [&str; 8] = [
    "script", "style", "xmp", "iframe", "noembed", "noframes", "textarea", "title",
];
/// The entities that are known without a semicolon, too.
static OLD: LazyLock<HashSet<&str>> = LazyLock::new(|| OLD_NAMES.split(' ').collect());
const OLD_NAMES: &str = "AElig AMP Aacute Acirc Agrave Aring Atilde Auml COPY Ccedil ETH Eacute Ecirc Egrave Euml GT \
     Iacute Icirc Igrave Iuml LT Ntilde Oacute Ocirc Ograve Oslash Otilde Ouml QUOT REG THORN Uacute Ucirc \
     Ugrave Uuml Yacute aacute acirc acute aelig agrave amp aring atilde auml brvbar ccedil cedil cent copy \
     curren deg divide eacute ecirc egrave eth euml frac12 frac14 frac34 gt iacute icirc iexcl igrave iquest \
     iuml laquo lt macr micro middot nbsp not ntilde oacute ocirc ograve ordf ordm oslash otilde ouml para \
     plusmn pound quot raquo reg sect shy sup1 sup2 sup3 szlig thorn times uacute ucirc ugrave uml uuml \
     yacute yen yuml";
/// Python reads no decimal number with more digits.
const MOST_DIGITS: usize = 4300;
/// The longest name of an entity.
const LONGEST_NAME: usize = 31;
/// How many names one value looks up and keeps: more than there are.
const MOST_NAMES: usize = 4096;
/// What the numbers from 128 to 159 stand for: a page means the letters of Windows by them.
const WINDOWS: &str = "€\u{81}‚ƒ„…†‡ˆ‰Š‹Œ\u{8d}Ž\u{8f}\u{90}‘’“”•–—˜™š›œ\u{9d}žŸ";

#[derive(Debug)]
pub enum Part<'a> {
    Tag(Tag<'a>),
    /// What is in a `style`, and in a `script`.
    Style(&'a str),
    Script(&'a str),
}

#[derive(Debug)]
pub struct Tag<'a> {
    /// In lower case.
    pub name: String,
    /// All of it, from `<` to `>`.
    pub text: &'a str,
}

/// A value holds a number that Python does not read.
#[derive(Debug, PartialEq)]
pub struct Unreadable;

/// A name in lower case, and its value when it has one.
pub type Attribute<'a> = (Cow<'a, str>, Option<Cow<'a, str>>);

/// The parts of a page, each with the place where it begins.
pub struct Parts<'a> {
    page: &'a str,
    at: usize,
    /// The element whose raw text comes next.
    raw: Option<String>,
}

fn is_gap(byte: u8) -> bool {
    matches!(byte, b'\t' | b'\n' | b'\r' | 0x0c | b' ')
}

/// Where `text` first has a byte from `at` on that does not fit.
fn past(text: &str, at: usize, fits: impl Fn(u8) -> bool) -> usize {
    let rest = text.as_bytes().get(at..).unwrap_or_default();
    let more = rest.iter().position(|byte| !fits(*byte));
    at + more.unwrap_or(rest.len())
}

/// Where the name of a tag ends that `text` begins with.
fn name_end(text: &str) -> usize {
    past(text, 0, |byte| {
        !is_gap(byte) && !matches!(byte, b'/' | b'>')
    })
}

/// The attribute at `at` as it is written: where its name ends, its value, and where it ends itself.
fn attribute(text: &str, at: usize) -> Option<(usize, Option<&str>, usize)> {
    let bytes = text.as_bytes();
    let before = *bytes.get(at.checked_sub(1)?)?;
    if !(is_gap(before) || matches!(before, b'\'' | b'"' | b'/')) {
        return None;
    }
    let first = *bytes.get(at)?;
    if is_gap(first) || matches!(first, b'/' | b'>') {
        return None;
    }
    // Its first letter may be an equals sign.
    let name = past(text, at + 1, |byte| {
        !is_gap(byte) && !matches!(byte, b'/' | b'=' | b'>')
    });
    let equals = past(text, name, is_gap);
    if bytes.get(equals) != Some(&b'=') {
        return Some((name, None, name));
    }
    let start = past(text, equals + 1, is_gap);
    let quote = match bytes.get(start) {
        Some(b'\'') => '\'',
        Some(b'"') => '"',
        _ => {
            let end = past(text, start, |byte| !is_gap(byte) && byte != b'>');
            return Some((name, Some(&text[start..end]), end));
        }
    };
    let value = &text[start + 1..];
    Some(match value.find(quote) {
        Some(length) => (name, Some(&value[..length]), start + length + 2),
        // A quote that never ends begins the next name. Before it the value is empty.
        None if start > equals + 1 => (name, Some(""), start - 1),
        None => (name, None, name),
    })
}

/// How long the tag is whose name `text` begins with, or `None` when it has no end.
fn whole(text: &str) -> Option<usize> {
    let between = |byte| is_gap(byte) || byte == b'/';
    let mut at = past(text, name_end(text), between);
    while let Some((_, _, end)) = attribute(text, at) {
        at = past(text, end, between);
    }
    (text.as_bytes().get(at) == Some(&b'>')).then_some(at + 1)
}

impl<'a> Parts<'a> {
    pub fn new(page: &'a str) -> Self {
        Self {
            page,
            at: 0,
            raw: None,
        }
    }

    /// Where the raw text ends that stands here: before the end tag of its element.
    fn raw_end(&self, name: &str) -> usize {
        let mut from = self.at;
        while let Some(found) = self.page[from..].find("</") {
            let start = from + found;
            let after = &self.page.as_bytes()[start + 2..];
            let is_its = after
                .get(..name.len())
                .is_some_and(|said| said.eq_ignore_ascii_case(name.as_bytes()))
                && after
                    .get(name.len())
                    .is_some_and(|byte| is_gap(*byte) || matches!(byte, b'/' | b'>'));
            if is_its {
                return start;
            }
            from = start + 2;
        }
        self.page.len()
    }

    /// Goes on behind the next `end`, or to the end of the page when there is none.
    fn skip(&mut self, from: usize, end: &str) {
        let found = self.page[from..].find(end);
        self.at = found.map_or(self.page.len(), |found| from + found + end.len());
    }

    fn skip_comment(&mut self, from: usize) {
        let rest = &self.page[from..];
        if let Some(short) = [">", "->"].iter().find(|end| rest.starts_with(**end)) {
            self.at = from + short.len();
            return;
        }
        let mut left = rest;
        while let Some(dashes) = left.find("--") {
            // Of more dashes the last two may be of the end.
            let after = left[dashes..].trim_start_matches('-');
            left = after.strip_prefix('!').unwrap_or(after);
            if let Some(behind) = left.strip_prefix('>') {
                self.at = self.page.len() - behind.len();
                return;
            }
            left = after;
        }
        self.at = self.page.len();
    }
}

impl<'a> Iterator for Parts<'a> {
    type Item = (usize, Part<'a>);

    fn next(&mut self) -> Option<Self::Item> {
        loop {
            if let Some(name) = self.raw.take() {
                let start = self.at;
                self.at = self.raw_end(&name);
                let text = &self.page[start..self.at];
                match name.as_str() {
                    "style" if !text.is_empty() => return Some((start, Part::Style(text))),
                    "script" if !text.is_empty() => return Some((start, Part::Script(text))),
                    _ => {}
                }
            }
            let start = self.at + self.page[self.at..].find('<')?;
            let after = &self.page[start + 1..];
            let is_letter = |at| {
                after
                    .as_bytes()
                    .get(at)
                    .is_some_and(u8::is_ascii_alphabetic)
            };
            if is_letter(0) {
                // Without its end all that is left belongs to it, and is nothing.
                let end = start + 1 + whole(after)?;
                self.at = end;
                let tag = Tag {
                    name: after[..name_end(after)].to_lowercase(),
                    text: &self.page[start..end],
                };
                if tag.name == "plaintext" && !tag.closes_itself() {
                    self.at = self.page.len();
                } else if RAW.contains(&tag.name.as_str()) && !tag.closes_itself() {
                    self.raw = Some(tag.name.clone());
                }
                return Some((start, Part::Tag(tag)));
            }
            if after.starts_with('/') && is_letter(1) {
                self.at = start + 2 + whole(&after[1..])?;
            } else if after.starts_with("!--") {
                self.skip_comment(start + 4);
            } else if after.starts_with("![CDATA[") {
                self.skip(start + 9, "]]>");
            } else if after.starts_with(['/', '!', '?']) {
                self.skip(start + 2, ">");
            } else {
                self.at = start + 1;
            }
        }
    }
}

impl<'a> Tag<'a> {
    /// Its attributes in their order, a name that comes twice included.
    pub fn attributes(&self) -> Attributes<'a> {
        let text = &self.text[1..];
        Attributes {
            text,
            at: gap_end(text, name_end(text)),
        }
    }

    fn closes_itself(&self) -> bool {
        let mut left = self.attributes();
        while left.step().is_some() {}
        left.text[left.at..].starts_with('/')
    }
}

/// Where what stands between two attributes ends. The slash that ends a tag is not of it.
fn gap_end(text: &str, mut at: usize) -> usize {
    loop {
        at = past(text, at, is_gap);
        if !text[at..].starts_with('/') || text[at..].starts_with("/>") {
            return at;
        }
        at += 1;
    }
}

pub struct Attributes<'a> {
    text: &'a str,
    at: usize,
}

impl<'a> Attributes<'a> {
    fn step(&mut self) -> Option<(&'a str, Option<&'a str>)> {
        let start = self.at;
        let (name, value, end) = attribute(self.text, start)?;
        self.at = gap_end(self.text, end);
        Some((&self.text[start..name], value))
    }
}

impl<'a> Iterator for Attributes<'a> {
    type Item = Result<Attribute<'a>, Unreadable>;

    fn next(&mut self) -> Option<Self::Item> {
        let (name, value) = self.step()?;
        let is_plain = !name
            .bytes()
            .any(|b| b.is_ascii_uppercase() || !b.is_ascii());
        let name = if is_plain {
            name.into()
        } else {
            name.to_lowercase().into()
        };
        Some(value.map(decoded).transpose().map(|value| (name, value)))
    }
}

/// The letters of the names that a value had so far.
type Names<'a> = HashMap<&'a str, Option<Cow<'static, str>>>;

/// A value with its entities as the letters they stand for.
fn decoded(value: &str) -> Result<Cow<'_, str>, Unreadable> {
    if !value.contains('&') {
        return Ok(value.into());
    }
    let mut out = String::with_capacity(value.len());
    let mut rest = value;
    let mut names = Names::new();
    while let Some(at) = rest.find('&') {
        let (before, from) = rest.split_at(at);
        out.push_str(before);
        let after = &from[1..];
        let (length, letters) = entity(after, &mut names)?;
        if let Some(letters) = letters {
            out.push_str(&letters);
        } else {
            out.push_str(&from[..=length]);
        }
        rest = &after[length..];
    }
    out.push_str(rest);
    Ok(out.into())
}

/// How many bytes behind an ampersand belong to it, and the letters they stand for, if any.
fn entity<'a>(
    after: &'a str,
    names: &mut Names<'a>,
) -> Result<(usize, Option<Cow<'static, str>>), Unreadable> {
    let is_ended = |end: usize| after[end..].starts_with(';');
    if let Some(number) = after.strip_prefix('#') {
        let is_hex = number.starts_with(['x', 'X']);
        let start = 1 + usize::from(is_hex);
        let end = past(after, start, |byte| {
            byte.is_ascii_digit() || is_hex && byte.is_ascii_hexdigit()
        });
        if start == end {
            return Ok((0, None));
        }
        let digits = &after[start..end];
        if !is_hex && digits.len() > MOST_DIGITS {
            return Err(Unreadable);
        }
        let letters = letter(digits, if is_hex { 16 } else { 10 });
        return Ok((end + usize::from(is_ended(end)), Some(letters)));
    }
    if !after.starts_with(|c: char| c.is_ascii_alphabetic()) {
        return Ok((0, None));
    }
    let end = past(after, 0, |byte| byte.is_ascii_alphanumeric());
    let name = &after[..end];
    let is_whole = is_ended(end);
    if !is_whole && (after[end..].starts_with('=') || !OLD.contains(name)) {
        return Ok((end, None));
    }
    let letters = match names.get(name) {
        Some(letters) => letters.clone(),
        None => {
            let letters = named(name);
            if names.len() < MOST_NAMES {
                names.insert(name, letters.clone());
            }
            letters
        }
    };
    Ok((end + usize::from(is_whole), letters))
}

/// The letters of an entity. The table is the one of the Markdown reader.
fn named(name: &str) -> Option<Cow<'static, str>> {
    if name.len() > LONGEST_NAME {
        return None;
    }
    #[cfg(test)]
    tests::LOOKS.set(tests::LOOKS.get() + 1);
    let written = format!("&{name};");
    let mut letters = String::new();
    for event in Parser::new(&written) {
        if let Event::Text(text) = event {
            letters.push_str(&text);
        }
    }
    (letters != written).then(|| letters.into())
}

fn letter(digits: &str, base: u32) -> Cow<'static, str> {
    const TOO_LARGE: u32 = 0x11_0000;
    let number = digits.chars().fold(0, |number: u32, digit| {
        (number * base + digit.to_digit(base).unwrap_or_default()).min(TOO_LARGE)
    });
    let is_nothing = matches!(number, 1..=8 | 0xb | 0xe..=0x1f | 0x7f | 0xfdd0..=0xfdef)
        || number < TOO_LARGE && number & 0xfffe == 0xfffe;
    let letter = match number {
        _ if is_nothing => return "".into(),
        0 => None,
        0x80..=0x9f => WINDOWS.chars().nth(number as usize - 0x80),
        number => char::from_u32(number),
    };
    letter.unwrap_or('\u{fffd}').to_string().into()
}

#[cfg(test)]
mod tests {
    use std::cell::Cell;

    use super::*;

    thread_local! {
        /// How often this thread looked a name up.
        pub static LOOKS: Cell<u32> = const { Cell::new(0) };
    }

    /// The names of the tags, each with the values of its attributes that say `a`.
    fn read(page: &str) -> Vec<(String, String)> {
        let tags = Parts::new(page).map(|(at, part)| match part {
            Part::Tag(tag) => {
                assert!(page[at..].starts_with(tag.text));
                let mine = tag.attributes().filter_map(Result::ok);
                let mine = mine.filter(|(name, _)| name == "a");
                let values = mine.map(|(_, value)| value.unwrap_or("-".into()));
                (tag.name.clone(), values.collect::<Vec<_>>().join("|"))
            }
            Part::Style(text) => ("in style".to_owned(), text.to_owned()),
            Part::Script(text) => ("in script".to_owned(), text.to_owned()),
        });
        tags.collect()
    }

    #[test]
    fn a_page_has_the_parts_that_python_finds() {
        for (page, found) in [
            ("<x a=1 A='2' a>", vec![("x", "1|2|-")]),
            ("<x a= '1><y a=2>", vec![("x", ""), ("y", "2")]),
            ("<x a='1><y a=2>", vec![]),
            ("<x/a=1/>", vec![("x", "1/")]),
            ("<x a='>'><!--><y>", vec![("x", ">"), ("y", "")]),
            ("<!-- <x> --!><y><!-", vec![("y", "")]),
            ("<!------x--><y>", vec![("y", "")]),
            ("<Script><x></scrip></script ><y>", {
                vec![("script", ""), ("in script", "<x></scrip>"), ("y", "")]
            }),
            ("<style/><y><title><x></title>", {
                vec![("style", ""), ("y", ""), ("title", "")]
            }),
            ("<x a='&#46;&period;&amp=&ampx&notit;'>", {
                vec![("x", "..&amp=&ampx&notit;")]
            }),
            ("<x a='&#x99;&#0;&#1;&#xD800;&lt'>", {
                vec![("x", "™\u{fffd}\u{fffd}<")]
            }),
        ] {
            let found: Vec<_> = found
                .iter()
                .map(|(name, a)| ((*name).to_owned(), (*a).to_owned()))
                .collect();
            assert_eq!(read(page), found, "{page}");
        }
    }

    #[test]
    fn a_hostile_page_takes_no_longer_than_its_size() {
        let start = std::time::Instant::now();
        for piece in [
            "-", "<x a='", "<!--", "</script", "<x a=\"'", "&#", "<", "<x a= '", "&a",
        ] {
            for before in ["", "<!--", "<script>", "<x a='"] {
                let page = before.to_owned() + &piece.repeat(400_000 / piece.len());
                for (_, part) in Parts::new(&page) {
                    if let Part::Tag(tag) = part {
                        tag.attributes().for_each(drop);
                    }
                }
            }
        }
        assert!(start.elapsed().as_secs() < 20, "{:?}", start.elapsed());
    }

    /// Each look into the table of names takes as long as reading a hundred letters. The looks are
    /// counted: how long they take depends on what else the computer does.
    #[test]
    fn a_name_that_comes_again_is_not_looked_up_again() {
        for (piece, letters, looks) in [
            ("&lt;", "<", 1),
            ("&a;", "&a;", 1),
            ("&a ", "&a ", 0), // no name without a semicolon
            ("&lt ", "< ", 1),
            ("&lt;&a;", "<&a;", 2),
        ] {
            LOOKS.set(0);
            let value = decoded(&piece.repeat(1000)).unwrap().into_owned();
            assert!(value == letters.repeat(1000), "{piece}");
            assert_eq!(LOOKS.get(), looks, "{piece}");
        }
    }
}
