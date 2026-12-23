//! Which addresses the model may name: any that was given or is on this PC, and no other that
//! carries a secret.
use std::sync::LazyLock;

use jarvis_secrets::masked;
use regex::Regex;

use crate::{
    FACTS, Given, SAID,
    alike::alike,
    given, shown,
    text::{in_name, is_digit, is_space},
    url::split,
};

/// Letters and digits in one run: a key.
const LONG_CODE: usize = FACTS.at("long_code").whole();
/// ... and in words that go from one to the other more than once, together.
const MIXED_CODE: usize = FACTS.at("mixed_code").whole();
/// The parts of an address that may hold one key together.
const PARTS: usize = FACTS.at("parts").whole();
/// The characters of the longest address that is looked at, as `shown` has it.
const SHOWN: usize = FACTS.at("shown_characters").whole();
/// ... and of one as it is written: each shown one may take twelve.
const WRITTEN: usize = 12 * SHOWN;
/// A run of a key's length that changes at every fourth character or more between letters and
/// digits, or from small letters to capitals: no words do.
const DENSE: usize = 4;
/// The characters of punctuation behind an address that may not be its own.
const STRIPPED: usize = 4;
const BEHIND: [char; 14] = [
    '.', ',', ';', ':', '!', '?', ')', ']', '}', '*', '_', '|', '~', '\\',
];
/// The digits of a card's number, and the fewest in each part of it but the last, unless each has as
/// many as the first. The parts of coordinates and dates are neither.
const CARD_DIGITS: std::ops::RangeInclusive<usize> = 13..=19;
const CARD_GROUP: usize = 4;
/// The most characters between two parts of it.
const CARD_GAP: usize = 8;

static CARD_BEGINS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("^(?:[3-6]|2(?:2[2-9]|[3-6]|7[01]|720))").unwrap());
static UUID: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new("(?i)(?:^|[^0-9a-z])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?:$|[^0-9a-z])")
        .unwrap()
});
/// However a browser reads it: a name and a password may stand before the host.
static ON_THIS_PC: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)^https?://(?:[^/?#@\\\s\x1c-\x1f]*@)?",
        r"(?:(?:[a-z0-9-]+\.)*localhost|127(?:\.[0-9]{1,3}){3}|\[::1\])(?::[0-9]+)?(?:[/?#]|$)"
    ))
    .unwrap()
});

/// Why `address` may not be opened, unless it may. The words never hold it.
pub fn refusal(address: &str, given: &Given) -> Option<String> {
    if given.has(address) {
        return None;
    }
    let address: String = address
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n')) // browsers drop them
        .collect();
    if ON_THIS_PC.is_match(&address) {
        return None;
    }
    let long = is_long(&address);
    let carried = if long { vec![] } else { carried(&address) };
    let why = if long || carried.iter().any(|one| one.whole.chars().count() > SHOWN) {
        const { SAID.at("long").words() }
    } else if carried.iter().any(is_secret) {
        const { SAID.at("secret").words() }
    } else {
        return None;
    };
    Some(const { SAID.at("opened").words() }.replace("{why}", why))
}

/// Whether an address holds a secret, or is too long to be checked for one.
pub(crate) fn exposes(address: &str) -> bool {
    if is_long(address) {
        return true;
    }
    let address = address.replace(['\t', '\r', '\n'], "");
    let mut carried = carried(&address).into_iter();
    carried.any(|one| one.whole.chars().count() > SHOWN || is_secret(&one))
}

fn is_long(address: &str) -> bool {
    address.chars().count() > WRITTEN
}

/// Whether an address in `text` holds a secret, also one cut over several of its parts.
pub(crate) fn holds_address(text: &str) -> bool {
    found(text).iter().any(|(_, address, _)| exposes(address))
}

/// A text as the audit log keeps it, without each address in it that holds a secret. The log keeps its
/// first `most` characters, and an address that begins there is read to its end.
pub fn without_secrets(text: &str, most: usize) -> String {
    let end = text.char_indices().nth(most + given::LONGEST);
    let text = end.map_or(text, |(end, _)| &text[..end]);
    let (mut kept, mut from) = (String::new(), 0);
    for (at, address, _) in found(text) {
        if exposes(address) {
            kept.push_str(&text[from..at]);
            kept.push_str(const { SAID.at("withheld").words() });
            from = at + address.len();
        }
    }
    kept + &text[from..]
}

/// Each address in `text`, as the ways it may be meant: whole, without the punctuation a sentence
/// puts behind it, and with a scheme where it has none.
pub(crate) fn written(text: &str) -> Vec<Vec<String>> {
    let ways = |(_, whole, has_scheme): (usize, &str, bool)| {
        // Markdown whose words are the address too.
        let mut way = whole.split_once("](").map_or(whole, |(address, _)| address);
        let mut ways = vec![way];
        while ways.len() <= STRIPPED
            && let Some(shorter) = way.strip_suffix(BEHIND)
        {
            way = shorter;
            ways.push(way);
        }
        if has_scheme {
            return ways.into_iter().map(str::to_owned).collect();
        }
        let with = |way| ["https://", "http://"].map(|scheme| format!("{scheme}{way}"));
        ways.into_iter().flat_map(with).collect()
    };
    found(text).into_iter().map(ways).collect()
}

/// Each address in `text`, where and as it stands there, and whether it has its scheme.
fn found(text: &str) -> Vec<(usize, &str, bool)> {
    let mut found = vec![];
    let (mut at, mut before) = (0, None);
    while let Some(c) = text[at..].chars().next() {
        let rest = &text[at..];
        let ends = |c: char| is_space(c) || matches!(c, '<' | '>' | '"' | '\'' | '`');
        let whole = beginning(rest, before).and_then(|(begin, has_scheme)| {
            let end = rest[begin..].find(ends).map_or(rest.len(), |n| begin + n);
            (end > begin).then_some((at, &rest[..end], has_scheme))
        });
        let taken = whole.map_or(&rest[..c.len_utf8()], |(_, whole, _)| whole);
        before = taken.chars().next_back();
        at += taken.len();
        found.extend(whole);
    }
    found
}

/// How many bytes the start of an address takes at the start of `text`, and whether that is its
/// scheme. It is a host with something asked of it otherwise.
fn beginning(text: &str, before: Option<char>) -> Option<(usize, bool)> {
    if let Some(scheme) = scheme(text) {
        return Some((scheme, true));
    }
    if before.is_some_and(|c| in_name(c) || matches!(c, '.' | '@' | '/' | ':')) {
        return None;
    }
    let host = text.find(|c| !in_name(c) && c != '.').unwrap_or(text.len());
    let labels: Vec<_> = text[..host].split('.').collect();
    if labels.len() < 2 || labels.iter().any(|label| label.is_empty()) {
        return None;
    }
    let after = &text[host..];
    let port = after.strip_prefix(':').map_or(0, |port| {
        let digits = port.find(|c| !is_digit(c)).unwrap_or(port.len());
        if digits == 0 { 0 } else { 1 + digits }
    });
    after[port..]
        .starts_with(['/', '?', '#'])
        .then_some((host + port, false))
}

fn scheme(text: &str) -> Option<usize> {
    let mut left = text.chars();
    // As Python folds case: the long s is an s.
    let mut next = |wanted: &[char]| left.next().is_some_and(|c| wanted.contains(&c));
    if !(next(&['h', 'H']) && next(&['t', 'T']) && next(&['t', 'T']) && next(&['p', 'P'])) {
        return None;
    }
    let rest = &text[4..];
    let rest = rest.strip_prefix(['s', 'S', '\u{17f}']).unwrap_or(rest);
    let rest = rest.strip_prefix("://")?;
    Some(text.len() - rest.len())
}

/// What an address carries, decoded.
#[derive(PartialEq, Eq)]
struct Carried {
    whole: String,
    /// Its values, with no parameter's name.
    values: String,
}

/// An address without the parts of its path that are a commit or a checksum, and nothing else.
fn without_checksums(address: &str) -> String {
    let (before, asked) = address.split_at(address.find(['?', '#']).unwrap_or(address.len()));
    let is_checksum =
        |part: &str| matches!(part.len(), 40 | 64) && part.bytes().all(|b| b.is_ascii_hexdigit());
    let mut last = ""; // the site's name stands behind an empty part
    let parts = before.split('/').map(|part| {
        let kept = if !last.is_empty() && is_checksum(part) {
            ""
        } else {
            part
        };
        last = part;
        kept
    });
    parts.collect::<Vec<_>>().join("/") + asked
}

/// What an address carries, in each form of `shown`.
fn carried(address: &str) -> Vec<Carried> {
    let address = without_checksums(address);
    let address = address.as_str();
    let text = |part: Option<String>| part.unwrap_or_default();
    let (site, path, query, fragment) = match split(address) {
        Some(parts) => {
            let (site, query) = (text(parts.netloc), text(parts.query));
            (site, parts.path, query, text(parts.fragment))
        }
        // It cannot be told apart, so all of it is a value.
        None => (
            String::new(),
            String::new(),
            address.to_owned(),
            String::new(),
        ),
    };
    let query = query.replace('+', " ");
    let values = query
        .split(['&', ';'])
        .map(|one| match one.split_once('=') {
            Some((name, "")) => name,
            Some((_, value)) => value,
            None => one,
        });
    let pieces: Vec<&str> = [address, &site, &path]
        .into_iter()
        .chain(values)
        .chain([fragment.as_str()])
        .collect();
    let forms: Vec<_> = pieces.iter().map(|piece| shown(&decoded(piece))).collect();
    let form = |last: bool| {
        let mut pieces = forms.iter().map(|forms| {
            let form = if last { forms.last() } else { forms.first() };
            decoded(form.map_or("", String::as_str))
        });
        let whole = pieces.next().unwrap_or_default();
        Carried {
            whole,
            values: pieces.collect::<Vec<_>>().join("\n"),
        }
    };
    let mut all: Vec<Carried> = vec![];
    for one in [form(false), form(true)] {
        let latin = Carried {
            whole: alike(&one.whole),
            values: alike(&one.values),
        };
        for way in [one, latin] {
            if !all.contains(&way) {
                all.push(way);
            }
        }
    }
    all
}

/// `text` with its percent-escapes undone until none is left, in one pass.
pub(crate) fn decoded(text: &str) -> String {
    let mut out: Vec<u8> = Vec::with_capacity(text.len());
    for byte in text.bytes() {
        out.push(byte);
        // What was undone may end another code.
        while let [.., b'%', high, low] = out[..]
            && let Some(high) = char::from(high).to_digit(16)
            && let Some(low) = char::from(low).to_digit(16)
        {
            out.truncate(out.len() - 3);
            out.push((high * 16 + low) as u8);
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Whether an address holds a secret, also one cut over several of its parts.
fn is_secret(carried: &Carried) -> bool {
    let is_masked = |text: &str| masked(text) != text;
    if is_masked(&carried.whole)
        || has_login(&carried.values)
        || has_code(&carried.whole)
        || has_card(&carried.values)
    {
        return true;
    }
    // A small word between two halves is no part of a key.
    let cut: Vec<_> = carried
        .values
        .split(|c| !in_name(c))
        .filter(|part| !part.bytes().all(|b| b.is_ascii_lowercase()))
        .collect();
    (0..cut.len().saturating_sub(1))
        .any(|start| is_masked(&cut[start..cut.len().min(start + PARTS)].concat()))
}

/// Whether a name and a password stand before the site.
fn has_login(values: &str) -> bool {
    let line = values.split('\n').next().unwrap_or_default();
    line.split_once(':')
        .is_some_and(|(_, rest)| rest.contains('@'))
}

/// Whether an address holds a long key or code, and not only words, dates and numbers.
fn has_code(text: &str) -> bool {
    let changes = |word: &str, counts: fn(u8, u8) -> bool| {
        let bytes = word.as_bytes();
        bytes
            .windows(2)
            .filter(|two| counts(two[0], two[1]))
            .count()
    };
    let mut mixed = 0;
    for word in text.split(|c: char| !c.is_ascii_alphanumeric()) {
        let changes = changes(word, is_change);
        if changes > 0 && word.len() >= LONG_CODE {
            return true;
        }
        if changes > 1 {
            mixed += word.len();
        }
    }
    let in_run = |c: char| c.is_ascii_alphanumeric() || matches!(c, '+' | '/' | '_' | '=' | '-');
    mixed >= MIXED_CODE
        || text
            .split(|c| !in_run(c))
            .any(|run| run.len() >= LONG_CODE && changes(run, is_turn) * DENSE >= run.len())
        || UUID.is_match(text)
}

fn is_change(before: u8, after: u8) -> bool {
    before.is_ascii_alphabetic() && after.is_ascii_digit()
        || before.is_ascii_digit() && after.is_ascii_alphabetic()
}

pub(crate) fn is_turn(before: u8, after: u8) -> bool {
    is_change(before, after) || before.is_ascii_lowercase() && after.is_ascii_uppercase()
}

/// Whether numbers that follow each other are a card's, one or several of them joined.
fn has_card(text: &str) -> bool {
    let text = with_plain_digits(text);
    let mut groups: Vec<&str> = vec![];
    let (mut rest, mut runs) = (text.as_str(), vec![]);
    while let Some(start) = rest.find(|c: char| c.is_ascii_digit()) {
        let gap = &rest[..start];
        if gap.chars().count() > CARD_GAP {
            runs.push(std::mem::take(&mut groups));
        }
        let number = &rest[start..];
        let end = number.find(|c: char| !c.is_ascii_digit());
        let end = end.unwrap_or(number.len());
        groups.push(&number[..end]);
        rest = &number[end..];
    }
    runs.push(groups);
    runs.iter().any(|run| {
        (0..run.len()).any(|start| {
            let mut number = String::new();
            for group in &run[start..] {
                number.push_str(group);
                if number.len() > *CARD_DIGITS.end() {
                    break;
                }
                if CARD_DIGITS.contains(&number.len()) && is_card(&number) {
                    return true;
                }
                let first = run[start].len();
                if group.len() != first && group.len().min(first) < CARD_GROUP {
                    break;
                }
            }
            false
        })
    })
}

/// Whether `number`, of a card's length, begins and ends as one.
pub(crate) fn is_card(number: &str) -> bool {
    CARD_BEGINS.is_match(number) && is_checked(number)
}

/// `text` with the digits of every script as the plain ones.
pub(crate) fn with_plain_digits(text: &str) -> String {
    let plain = |c: char| {
        // Unicode has the ten of a script in a row, and no script ends within ten.
        let before = (0..u32::from(c)).rev().map(char::from_u32);
        let before = before.take_while(|c| c.is_some_and(is_digit)).count();
        char::from_digit((before % 10) as u32, 10).unwrap_or(c)
    };
    text.chars()
        .map(|c| {
            if !c.is_ascii() && is_digit(c) {
                plain(c)
            } else {
                c
            }
        })
        .collect()
}

/// Whether the last digit of `number` is the one the others ask for (Luhn).
fn is_checked(number: &str) -> bool {
    let digits = number.bytes().rev().map(|b| usize::from(b - b'0'));
    let sum: usize = digits
        .enumerate()
        .map(|(place, digit)| {
            let value = digit * (1 + place % 2);
            if value > 9 { value - 9 } else { value }
        })
        .sum();
    sum.is_multiple_of(10)
}
