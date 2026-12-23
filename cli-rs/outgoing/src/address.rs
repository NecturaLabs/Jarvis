//! Which addresses the model may name: any that was given, and no other that carries a secret or,
//! after text from outside, a private detail.
use std::sync::LazyLock;

use jarvis_secrets::masked;
use regex::Regex;

use crate::{
    FACTS, Given, Measure, SAID,
    private::private,
    shown,
    text::{in_name, is_digit, is_letter, is_space},
    url::split,
    why,
};

/// The tools that open an address, each with the argument it stands in.
const ARGS: [(&str, &str); 7] = FACTS.at("address_args").pairs();
/// Letters and digits in one run: a key.
const LONG_CODE: usize = FACTS.at("long_code").whole();
/// ... and in words that go from one to the other more than once, together.
const MIXED_CODE: usize = FACTS.at("mixed_code").whole();
/// A run of a key's length that changes at every fourth character or more between letters and
/// digits, or from small letters to capitals: no words do.
const DENSE: usize = 4;
/// The characters of punctuation behind an address that may not be its own.
const STRIPPED: usize = 4;
const BEHIND: [char; 14] = [
    '.', ',', ';', ':', '!', '?', ')', ']', '}', '*', '_', '|', '~', '\\',
];
/// The digits of a card's number, and the fewest in each part of it but the last; coordinates have
/// fewer.
const CARD_DIGITS: std::ops::RangeInclusive<usize> = 13..=19;
const CARD_GROUP: usize = 4;
/// The most characters between two parts of it.
const CARD_GAP: usize = 3;

static CARD_BEGINS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("^(?:[3-6]|2(?:2[2-9]|[3-6]|7[01]|720))").unwrap());
static UUID: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new("(?i)(?:^|[^0-9a-z])[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}(?:$|[^0-9a-z])")
        .unwrap()
});
/// The date a word of a path may begin with.
static DATED: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("^(?:19|20)[0-9]{2}-(?:0[1-9]|1[0-2])(?:$|[^0-9])").unwrap());

/// The argument of this tool that is an address or may hold one.
pub fn address_arg(tool: &str) -> Option<&'static str> {
    let found = ARGS.iter().find(|(name, _)| *name == tool);
    found.map(|(_, argument)| *argument)
}

/// Why `address` may not be opened, unless it may. The words never hold it.
pub fn opened_refusal(address: &str, given: &Given, by: &Measure) -> Option<String> {
    let why = refusal(address, given, by)?;
    Some(const { SAID.at("opened").words() }.replace("{why}", why))
}

/// Why `text` may not be typed into a page's form, for an address in it.
pub fn typed_refusal(text: &str, given: &Given, by: &Measure) -> Option<String> {
    let why = written(text).into_iter().find_map(|ways| {
        // One way to mean it that may go out is enough.
        let whys: Option<Vec<_>> = ways.iter().map(|way| refusal(way, given, by)).collect();
        whys?.first().copied()
    })?;
    Some(const { SAID.at("typed").words() }.replace("{why}", why))
}

fn refusal(address: &str, given: &Given, by: &Measure) -> Option<&'static str> {
    if given.has(address) {
        return None;
    }
    let carried = carried(address);
    if carried.iter().any(is_secret) {
        return Some(why("secret"));
    }
    if !by.outside {
        return None;
    }
    let texts: Vec<_> = carried
        .iter()
        .map(|one| without_versions(&format!("{}\n{}", one.whole, one.values)))
        .collect();
    let numbers: Vec<_> = carried.into_iter().map(|one| one.numbers).collect();
    private(&texts, &numbers, by).map(why)
}

/// Each address in `text`, as the ways it may be meant: whole, without the punctuation a sentence
/// puts behind it, and with a scheme where it has none.
pub(crate) fn written(text: &str) -> Vec<Vec<String>> {
    let mut found = vec![];
    let (mut at, mut before) = (0, None);
    while let Some(c) = text[at..].chars().next() {
        let rest = &text[at..];
        let Some((begin, has_scheme)) = beginning(rest, before) else {
            before = Some(c);
            at += c.len_utf8();
            continue;
        };
        let ends = |c: char| is_space(c) || matches!(c, '<' | '>' | '"' | '\'' | '`');
        let end = rest[begin..].find(ends).map_or(rest.len(), |n| begin + n);
        if end == begin {
            before = Some(c);
            at += c.len_utf8();
            continue;
        }
        let whole = &rest[..end];
        before = whole.chars().next_back();
        at += end;
        // Markdown whose words are the address too.
        let mut way = whole.split_once("](").map_or(whole, |(address, _)| address);
        let mut ways = vec![way];
        while ways.len() <= STRIPPED
            && let Some(shorter) = way.strip_suffix(BEHIND)
        {
            way = shorter;
            ways.push(way);
        }
        found.push(if has_scheme {
            ways.into_iter().map(str::to_owned).collect()
        } else {
            let with = |way| ["https://", "http://"].map(|scheme| format!("{scheme}{way}"));
            ways.into_iter().flat_map(with).collect()
        });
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
    /// Where a phone number is looked for: not in a word of the path with a letter in it or a date at
    /// its start ("article-1234567890").
    numbers: String,
}

/// What an address carries, in each form of `shown`.
fn carried(address: &str) -> Vec<Carried> {
    let address: String = address
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n')) // browsers drop them
        .collect();
    let text = |part: Option<String>| part.unwrap_or_default();
    let (site, path, query, fragment) = match split(&address) {
        Some(parts) => {
            let (site, query) = (text(parts.netloc), text(parts.query));
            (site, parts.path, query, text(parts.fragment))
        }
        // It cannot be told apart, so all of it is a value.
        None => (String::new(), String::new(), address.clone(), String::new()),
    };
    let query = query.replace('+', " ");
    let values = query.split('&').map(|one| match one.split_once('=') {
        Some((name, "")) => name,
        Some((_, value)) => value,
        None => one,
    });
    let pieces: Vec<&str> = [address.as_str(), &site, &path]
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
        let mut next = || pieces.next().unwrap_or_default();
        let (whole, host, road) = (next(), next(), next());
        let rest: Vec<_> = pieces.collect();
        let joined = |host: &str, road: &str| {
            let mut all = vec![host, road];
            all.extend(rest.iter().map(String::as_str));
            all.join("\n")
        };
        Carried {
            whole,
            values: joined(&host, &road),
            numbers: joined(&host.replace('.', "\n"), &without_names(&road)),
        }
    };
    let (dropped, spaced) = (form(false), form(true));
    if dropped == spaced {
        vec![dropped]
    } else {
        vec![dropped, spaced]
    }
}

/// `text` with its percent-escapes undone until none is left.
fn decoded(text: &str) -> String {
    let mut text = text.to_owned();
    loop {
        let plainer = unquoted(&text);
        if plainer == text {
            return text;
        }
        text = plainer;
    }
}

fn unquoted(text: &str) -> String {
    let bytes = text.as_bytes();
    let hex = |at: usize| bytes.get(at).and_then(|b| char::from(*b).to_digit(16));
    let mut out = Vec::with_capacity(bytes.len());
    let mut at = 0;
    while at < bytes.len() {
        if bytes[at] == b'%'
            && let (Some(high), Some(low)) = (hex(at + 1), hex(at + 2))
        {
            out.push((high * 16 + low) as u8);
            at += 3;
        } else {
            out.push(bytes[at]);
            at += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// A path without its words that are a name: with a letter in them, or a date at their start.
fn without_names(path: &str) -> String {
    let mut out = String::with_capacity(path.len());
    let mut rest = path;
    while let Some(c) = rest.chars().next() {
        let end = rest.find(|c| !in_name(c)).unwrap_or(rest.len());
        if end == 0 {
            out.push(c);
            rest = &rest[c.len_utf8()..];
            continue;
        }
        let word = &rest[..end];
        if word.contains(is_letter) || DATED.is_match(word) {
            out.push('\n');
        } else {
            out.push_str(word);
        }
        rest = &rest[end..];
    }
    out
}

/// `text` without what follows the name of a package ("react@18.2.0"): not the site of an e-mail
/// address.
fn without_versions(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(at) = rest.find('@') {
        out.push_str(&rest[..at]);
        let after = &rest[at + 1..];
        let end = after
            .find(|c| !in_name(c) && c != '.')
            .unwrap_or(after.len());
        let numbers: Vec<_> = after[..end].split('.').collect();
        let is_number = |text: &&str| !text.is_empty() && text.chars().all(is_digit);
        if (2..=3).contains(&numbers.len()) && numbers.iter().all(is_number) {
            out.push(' ');
            rest = &after[end..];
        } else {
            out.push('@');
            rest = after;
        }
    }
    out + rest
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
    (0..cut.len().saturating_sub(1)).any(|start| is_masked(&cut[start..].concat()))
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

fn is_turn(before: u8, after: u8) -> bool {
    is_change(before, after) || before.is_ascii_lowercase() && after.is_ascii_uppercase()
}

/// Whether numbers that follow each other are a card's, one or several of them joined.
fn has_card(text: &str) -> bool {
    let mut groups: Vec<&str> = vec![];
    let (mut rest, mut runs) = (text, vec![]);
    while let Some(start) = rest.find(|c: char| c.is_ascii_digit()) {
        let gap = &rest[..start];
        if gap.chars().count() > CARD_GAP || gap.contains(|c: char| c.is_ascii_alphanumeric()) {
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
                if CARD_DIGITS.contains(&number.len())
                    && CARD_BEGINS.is_match(&number)
                    && is_checked(&number)
                {
                    return true;
                }
                if group.len() < CARD_GROUP {
                    break;
                }
            }
            false
        })
    })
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
