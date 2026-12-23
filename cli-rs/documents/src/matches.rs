//! What is taken out of a document. The shapes are in `contracts/document.json`, the same for Python.
//! Text is compared as a reader sees it (`plain`); a span is a range of bytes of the text as it was.
use crate::{MARKER, Result};
use jarvis_contracts::DOCUMENT;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashSet},
    ops::Range,
    sync::LazyLock,
};

#[derive(Clone, Copy, Deserialize, Serialize, Eq, PartialEq, Ord, PartialOrd, Debug, Hash)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Field {
    DateOfBirth,
    Email,
    Phone,
    RecordNumber,
}

pub(crate) type Counts = BTreeMap<Field, usize>;

pub(crate) static RULES: LazyLock<Value> =
    LazyLock::new(|| serde_json::from_str(DOCUMENT).expect("contracts/document.json"));

/// A shape that takes no account of capitals.
fn shape(group: &str, field: &str, around: [&str; 2]) -> Regex {
    let [before, after] = around;
    let text = RULES[group][field].as_str().expect("a shape");
    Regex::new(&format!("(?i){before}(?:{text}){after}")).expect("a shape")
}

// The text after a number is part of the shape: a longer number would otherwise pass for a short one.
static PHONE: LazyLock<Regex> = LazyLock::new(|| shape("values", "phone", ["(", r")(?:\D|\z)"]));
static EMAIL: LazyLock<Regex> = LazyLock::new(|| shape("values", "email", ["", ""]));
static DATE: LazyLock<Regex> = LazyLock::new(|| shape("values", "date_of_birth", ["", ""]));
static RECORD: LazyLock<Regex> = LazyLock::new(|| shape("values", "record_number", ["", ""]));
static DOB: LazyLock<Regex> = LazyLock::new(|| shape("labels", "date_of_birth", ["", ""]));
static MRN: LazyLock<Regex> = LazyLock::new(|| shape("labels", "record_number", ["", ""]));
static AFTER_DOB: LazyLock<Regex> = LazyLock::new(|| shape("values", "date_of_birth", [r"\A", ""]));
static AFTER_MRN: LazyLock<Regex> = LazyLock::new(|| shape("values", "record_number", [r"\A", ""]));
static LABELS: LazyLock<[(Field, Regex); 2]> = LazyLock::new(|| {
    let before = format!(r"\A{}", RULES["before_label"].as_str().expect("a shape"));
    [
        (
            Field::DateOfBirth,
            shape("labels", "date_of_birth", [&before, r"\z"]),
        ),
        (
            Field::RecordNumber,
            shape("labels", "record_number", [&before, r"\z"]),
        ),
    ]
});
static UNSEEN: LazyLock<Regex> = LazyLock::new(|| class("unseen"));
static DASHES: LazyLock<Regex> = LazyLock::new(|| class("dashes"));
/// What only names or measures something in the file's own terms: a number, a colour, a GUID.
static TECHNICAL: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?|[0-9A-Fa-f]+|\{?[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}\}?)$").unwrap()
});
/// A record number or date this short may be anything where no label stands beside it.
pub(crate) const TELLING: usize = 5;

fn class(name: &str) -> Regex {
    Regex::new(&format!("[{}]", RULES[name].as_str().expect("characters"))).expect("characters")
}

/// Text as a reader sees it: without marks that have no width, with one kind of space, dash and
/// digit. `at` holds where each byte of it stood, and the end.
struct Plain {
    text: String,
    at: Vec<usize>,
}

impl Plain {
    fn new(text: &str) -> Self {
        let mut plain = Self {
            text: String::with_capacity(text.len()),
            at: Vec::with_capacity(text.len() + 1),
        };
        if text.is_ascii() {
            plain.text = text.replace(|c: char| c.is_ascii_whitespace(), " ");
            plain.at.extend(0..=text.len());
            return plain;
        }
        let mut one = [0; 4];
        for (i, c) in text.char_indices() {
            let seen: &str = c.encode_utf8(&mut one);
            let c = match c {
                _ if c.is_ascii() && !c.is_whitespace() => c,
                _ if UNSEEN.is_match(seen) => continue,
                _ if c.is_whitespace() => ' ',
                _ if DASHES.is_match(seen) => '-',
                '\u{ff01}'..='\u{ff5e}' => {
                    char::from_u32(c as u32 - 0xfee0).expect("a full-width form")
                }
                _ => c,
            };
            plain.text.push(c);
            plain.at.resize(plain.text.len(), i);
        }
        plain.at.push(text.len());
        plain
    }

    /// Where a span of the plain text stood, up to the end of its last character.
    fn back(&self, span: Range<usize>, text: &str) -> Range<usize> {
        let last = self.at[span.end - 1];
        let width = text[last..].chars().next().map_or(0, char::len_utf8);
        self.at[span.start]..last + width
    }
}

impl Field {
    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::DateOfBirth => "date_of_birth",
            Self::RecordNumber => "record_number",
            Self::Email => "email",
            Self::Phone => "phone",
        }
    }

    /// Dates and record numbers count only beside their label.
    fn labels(self) -> Option<(&'static Regex, &'static Regex)> {
        match self {
            Self::DateOfBirth => Some((&DOB, &AFTER_DOB)),
            Self::RecordNumber => Some((&MRN, &AFTER_MRN)),
            _ => None,
        }
    }

    fn within(self, text: &str, labeled: bool) -> Vec<Range<usize>> {
        if !labeled && let Some((labels, value)) = self.labels() {
            return labels
                .find_iter(text)
                .filter_map(|label| {
                    let found = value.find(&text[label.end()..])?;
                    let joined = self == Self::RecordNumber && found.as_str().starts_with('-');
                    let start = if joined { label.start() } else { label.end() };
                    Some(start..label.end() + found.end())
                })
                .collect();
        }
        match self {
            Self::Phone => phones(text),
            Self::Email => EMAIL
                .find_iter(text)
                .map(|m| emailed(text, m.range()))
                .collect(),
            Self::DateOfBirth => DATE.find_iter(text).map(|m| m.range()).collect(),
            Self::RecordNumber => RECORD.find_iter(text).map(|m| m.range()).collect(),
        }
    }

    /// Whether `text` is nothing but such a value, and where such values are in it.
    pub(crate) fn beside_label(self, text: &str) -> (bool, Vec<Range<usize>>) {
        let plain = Plain::new(text);
        let found = self.within(&plain.text, true);
        let whole = found.len() == 1 && plain.text[found[0].clone()].trim() == plain.text.trim();
        (whole, found)
    }
}

fn phones(text: &str) -> Vec<Range<usize>> {
    let mut from = 0;
    let mut spans = vec![];
    while let Some(found) = PHONE.captures_at(text, from) {
        let phone = found.get(1).expect("the number");
        let within = text[..phone.start()].chars().next_back();
        if within.is_some_and(char::is_numeric) {
            from = phone.start() + phone.as_str().chars().next().map_or(1, char::len_utf8);
            continue;
        }
        spans.push(phone.range());
        from = phone.end();
    }
    spans
}

/// Leave the words around an address that are written without spaces, as in Chinese or Thai.
fn emailed(text: &str, span: Range<usize>) -> Range<usize> {
    let unspaced = |c: char| {
        matches!(c, '\u{0e00}'..='\u{0eff}' | '\u{1000}'..='\u{109f}' | '\u{1780}'..='\u{17ff}'
            | '\u{2e80}'..='\u{9fff}' | '\u{f900}'..='\u{faff}' | '\u{20000}'..='\u{3ffff}')
    };
    let (mut start, mut end) = (span.start, span.end);
    let at = start + text[span.clone()].rfind('@').expect("an address");
    if text[..at].chars().next_back().is_some_and(|c| c.is_ascii())
        && let Some((i, c)) = text[start..at].char_indices().rfind(|(_, c)| unspaced(*c))
    {
        start += i + c.len_utf8();
    }
    let host = &text[at + 1..end];
    if host.starts_with(|c: char| c.is_ascii())
        && let Some(i) = host.find(unspaced)
        && host[..i].contains('.')
    {
        end = at + 1 + i;
    }
    start..end
}

/// The field that a whole text, such as a cell's, is the label of.
pub(crate) fn label(text: &str) -> Option<Field> {
    if text.len() > 160 {
        return None;
    }
    let plain = Plain::new(text);
    LABELS
        .iter()
        .find(|(_, shape)| shape.is_match(plain.text.trim()))
        .map(|(f, _)| *f)
}

/// The fields to take out, how often each was found, and the values that a label told.
#[derive(Default)]
pub(crate) struct Sought {
    pub counts: Counts,
    known: HashSet<(Field, String)>,
}

impl Sought {
    pub(crate) fn new(counts: Counts) -> Self {
        Self {
            counts,
            known: HashSet::new(),
        }
    }

    /// The same search with nothing found so far, to look a result over.
    pub(crate) fn again(&self) -> Self {
        let counts = self.counts.keys().map(|f| (*f, 0)).collect();
        Self {
            counts,
            known: self.known.clone(),
        }
    }

    fn told(&mut self, field: Field, value: &str) {
        let value = value.trim();
        if value.len() >= TELLING && value.contains(char::is_numeric) {
            self.known.insert((field, value.to_lowercase()));
        }
    }

    /// A value is taken out where nothing names it too, once a label has told what it is.
    fn known(&self, field: Field, text: &str) -> Vec<Range<usize>> {
        if self.known.is_empty() || field.labels().is_none() {
            return vec![];
        }
        let is = |span: &Range<usize>| {
            self.known
                .contains(&(field, text[span.clone()].to_lowercase()))
        };
        field
            .within(text, true)
            .into_iter()
            .filter_map(|span| {
                let after = text[span.clone()]
                    .find(' ')
                    .map(|i| span.start + i + 1..span.end);
                Some(span).filter(is).or_else(|| after.filter(is))
            })
            .collect()
    }

    /// Where each field is in `plain` text, which stands beside or below the `label` of one.
    fn look(&self, plain: &str, label: Option<Field>) -> Vec<(Field, Vec<Range<usize>>)> {
        self.counts
            .keys()
            .map(|&field| {
                let mut found = field.within(plain, label == Some(field));
                found.extend(self.known(field, plain));
                (field, merged(found))
            })
            .collect()
    }

    pub(crate) fn spans(&mut self, text: &str, label: Option<Field>) -> Vec<Range<usize>> {
        let plain = Plain::new(text);
        let mut spans = vec![];
        for (field, found) in self.look(&plain.text, label) {
            if field.labels().is_some() {
                for span in &found {
                    self.told(field, &plain.text[span.clone()]);
                }
            }
            *self.counts.entry(field).or_default() += found.len();
            spans.extend(found);
        }
        merged(spans)
            .into_iter()
            .map(|span| plain.back(span, text))
            .collect()
    }

    /// Where the fields go on from one line to the next, beside the `have` of each: ranges of
    /// `first` and of `second`. An address or number may have been broken at a mark in it.
    #[cfg(target_os = "linux")] // pages are only drawn there
    pub(crate) fn across(
        &mut self,
        [first, second]: [&str; 2],
        have: &[Range<usize>],
        label: Option<Field>,
    ) -> Vec<[Range<usize>; 2]> {
        let first = first.trim_end();
        let last = first.rsplit(' ').next().unwrap_or(first);
        let broken = last.ends_with(['-', '@', '_', '/'])
            || (last.ends_with('.') && last.contains('@'))
            || second.starts_with(['@', '.', '-']);
        let mut spans = vec![];
        for glue in if broken { &[" ", ""][..] } else { &[" "] } {
            let from = first.len() + glue.len();
            let joined = format!("{first}{glue}{second}");
            let plain = Plain::new(&joined);
            for (field, found) in self.look(&plain.text, label) {
                for span in found {
                    let at = plain.back(span.clone(), &joined);
                    let crosses = at.start < first.len() && at.end > from;
                    let named = field.labels().is_some() && at.start >= from;
                    let ours = [
                        at.start.min(first.len())..at.end.min(first.len()),
                        at.start.max(from) - from..at.end.max(from) - from,
                    ];
                    let known = have
                        .iter()
                        .any(|h| h.start <= ours[1].start && ours[1].end <= h.end);
                    if (crosses || (named && !known)) && !spans.contains(&ours) {
                        self.told(field, &plain.text[span]);
                        *self.counts.entry(field).or_default() += 1;
                        spans.push(ours);
                    }
                }
            }
        }
        spans
    }

    /// Count a whole cell that is taken out for the label over or beside it.
    pub(crate) fn cleared(&mut self, field: Field, value: &str) {
        *self.counts.entry(field).or_default() += 1;
        let plain = Plain::new(value).text;
        if field == Field::DateOfBirth && day(&plain) {
            self.known.insert((field, plain.trim().to_owned()));
        }
        for span in field.within(&plain, true) {
            self.told(field, &plain[span]);
        }
    }

    /// The date of birth, where a cell holds it as a bare number.
    pub(crate) fn is_day(&self, value: &str) -> bool {
        self.known
            .contains(&(Field::DateOfBirth, value.trim().to_owned()))
            && self.counts.contains_key(&Field::DateOfBirth)
            && day(value)
    }

    /// Where they are in what a reader does not see at once. That is not counted. `written` tells
    /// that people write there; elsewhere a bare number is the file's own.
    pub(crate) fn unseen(&self, text: &str, written: bool) -> Vec<Range<usize>> {
        if self.counts.is_empty() || (!written && TECHNICAL.is_match(text.trim())) {
            return vec![];
        }
        let plain = Plain::new(text);
        let found = self
            .look(&plain.text, None)
            .into_iter()
            .flat_map(|(_, spans)| spans);
        merged(found.collect())
            .into_iter()
            .map(|span| plain.back(span, text))
            .collect()
    }
}

/// Whether a sheet may hold a date of birth as this number of days.
fn day(text: &str) -> bool {
    let days = text.trim().parse::<f64>();
    days.is_ok_and(|n| (1000. ..100_000.).contains(&n))
}

/// A text as a reader sees it, and without its spaces: a file may have them anywhere.
pub(crate) fn bare(text: &str) -> String {
    Plain::new(text).text.replace(' ', "")
}

/// Where a phrase is in a text, both as a reader sees them.
pub(crate) fn phrase(text: &str, target: &str) -> Vec<Range<usize>> {
    let (plain, target) = (Plain::new(text), Plain::new(target).text);
    if target.is_empty() {
        return vec![];
    }
    let found = plain.text.match_indices(&target);
    found
        .map(|(i, one)| plain.back(i..i + one.len(), text))
        .collect()
}

pub(crate) fn masked(text: &str, spans: &[Range<usize>]) -> String {
    let mut out = String::new();
    let mut from = 0;
    for span in spans {
        out.push_str(&text[from..span.start]);
        out.push_str(MARKER);
        from = span.end;
    }
    out + &text[from..]
}

pub(crate) fn merged(mut spans: Vec<Range<usize>>) -> Vec<Range<usize>> {
    spans.sort_unstable_by_key(|m| m.start);
    let mut merged: Vec<Range<usize>> = vec![];
    for range in spans {
        if let Some(prev) = merged.last_mut()
            && prev.end > range.start
        {
            prev.end = prev.end.max(range.end);
        } else {
            merged.push(range);
        }
    }
    merged
}

/// A cell of a table: what it says, and the columns it goes over.
pub(crate) struct Cell {
    pub row: u32,
    pub columns: Range<u32>,
    pub text: String,
}

/// What a label says of another cell.
#[derive(Clone, Copy, PartialEq, Debug)]
pub(crate) enum Told {
    /// It stands beside the label, which is not the head of a column.
    Beside(Field),
    /// It stands in the column below the label.
    Below(Field),
}

const MAX_WIDTH: u32 = 256;
/// How many places all cells may take together. Labels merged over whole columns would take any number.
const MAX_PLACES: usize = 2_000_000;

/// Which cells a label tells the field of. A label tells of the next filled cell of its row when that
/// holds such a value, and of its column when one of the cells below does. `serial`: a date may be a
/// bare number, as in a sheet.
pub(crate) fn told(cells: &[Cell], serial: bool) -> Result<Vec<Option<Told>>> {
    let mut found = vec![None; cells.len()];
    let labels: Vec<_> = cells.iter().map(|c| label(&c.text)).collect();
    if labels.iter().all(Option::is_none) {
        return Ok(found);
    }
    let mut order: Vec<usize> = (0..cells.len())
        .filter(|i| !cells[*i].text.trim().is_empty())
        .collect();
    order.sort_by_key(|i| (cells[*i].row, cells[*i].columns.start));
    let first = order
        .iter()
        .map(|i| cells[*i].columns.start)
        .min()
        .unwrap_or(0);
    let day = |field, text: &str| serial && field == Field::DateOfBirth && day(text);
    let is = |field: Field, text: &str| field.beside_label(text).0 || day(field, text);
    let mut beside = HashSet::new();
    let mut columns: BTreeMap<u32, Vec<usize>> = BTreeMap::new();
    let mut places = MAX_PLACES;
    for (n, &i) in order.iter().enumerate() {
        let wide = cells[i].columns.end.min(cells[i].columns.start + MAX_WIDTH);
        let takes = if labels[i].is_some() {
            wide.saturating_sub(cells[i].columns.start)
        } else {
            1
        };
        places = places.checked_sub(takes as usize).ok_or("table size")?;
        for column in cells[i].columns.start..if labels[i].is_some() {
            wide
        } else {
            cells[i].columns.start + 1
        } {
            columns.entry(column).or_default().push(i);
        }
        let Some(field) = labels[i] else { continue };
        let Some(&next) = order.get(n + 1).filter(|j| cells[**j].row == cells[i].row) else {
            continue;
        };
        if labels[next].is_some() {
            continue;
        }
        let text = &cells[next].text;
        let (whole, spans) = field.beside_label(text);
        let begins = spans.first().is_some_and(|s| s.start == 0);
        if whole || day(field, text) || begins || (field == Field::DateOfBirth && !spans.is_empty())
        {
            found[next] = Some(Told::Beside(field));
            beside.insert(i);
        }
    }
    for column in columns.values() {
        for (n, &i) in column.iter().enumerate() {
            let Some(field) = labels[i] else { continue };
            let below = &column[n + 1..];
            let end = below
                .iter()
                .position(|j| labels[*j].is_some())
                .unwrap_or(below.len());
            let below = &below[..end];
            let values = below.iter().filter(|j| is(field, &cells[**j].text)).count();
            let head = if beside.contains(&i) {
                values > 0 && values * 2 >= below.len()
            } else {
                values > 0 || cells[i].columns.start > first
            };
            for &j in below.iter().filter(|_| head) {
                found[j].get_or_insert(Told::Below(field));
            }
        }
    }
    Ok(found)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn values_are_found_as_a_reader_sees_them() {
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/document.json")).unwrap();
        for case in cases["found"].as_array().unwrap() {
            let field: Field = serde_json::from_value(case["field"].clone()).unwrap();
            let text = case["text"].as_str().unwrap();
            let mut left = text.to_owned();
            let spans = Sought::new(Counts::from([(field, 0)])).spans(text, None);
            for span in spans.into_iter().rev() {
                left.replace_range(span, "[]");
            }
            assert_eq!(left, case["left"], "{text}");
        }
    }
}
