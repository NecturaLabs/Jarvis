//! What a search may not carry off this PC (ADR 0009, amended 2026-12-08).
//!
//! The model writes a query, so text from a page could have it put something private there, and the
//! public search engines keep what they are sent. A secret is always refused. Once text from outside
//! is in the request or the conversation it remembers, so are e-mail addresses, phone numbers, the
//! addresses of this PC and its networks, the user's own details, and a kept memory word for word.
//!
//! The content is checked, never how it was asked. `contracts/cases/outgoing.json` holds this and
//! `web/outgoing.py` to the same answers.

use std::net::{Ipv4Addr, Ipv6Addr};

use serde::Deserialize;
use unicase::UniCase;
use unicode_normalization::UnicodeNormalization as _;
use unicode_properties::{GeneralCategory, GeneralCategoryGroup, UnicodeGeneralCategory as _};

use crate::{
    facts::{self, FACTS},
    guard::is_public,
    text::is_space,
};

/// The most a separator between two digits of a phone number takes.
const BETWEEN_DIGITS: usize = 2;

#[derive(Deserialize)]
pub struct Limits {
    phone_digits: Digits,
    local_names: Vec<String>,
    detail: Detail,
    quote_characters: usize,
}

#[derive(Deserialize)]
struct Digits {
    least: usize,
    most: usize,
}

#[derive(Deserialize)]
struct Detail {
    characters: usize,
    words: usize,
}

/// A query, and what it is measured by.
#[derive(Deserialize)]
pub struct Asked {
    pub query: String,
    /// Whether text from outside is in the request or the conversation it remembers.
    pub outside: bool,
    /// The user's own details as they set them.
    pub mine: Vec<String>,
    /// Memories that bear on the query.
    pub kept: Vec<String>,
    /// The user's own words of the request.
    pub said: String,
}

/// Why a query may not be sent to the search engines. The words name the kind of text, never the
/// text.
pub fn refusal(asked: &Asked) -> Option<&'static str> {
    let query = shown(&asked.query);
    let of_the_user = || {
        let query = plain(&query);
        let said = plain(&asked.said);
        if asked.mine.iter().any(|detail| carries(&query, detail)) {
            return Some("detail");
        }
        let mut kept = asked.kept.iter();
        kept.any(|kept| quotes(&query, kept, &said))
            .then_some("quote")
    };
    let why = private(&query, asked.outside);
    let why = why.or_else(|| asked.outside.then(of_the_user).flatten())?;
    Some(facts::plain("outgoing", why))
}

/// Why the service that knows where places are may not be asked for `place`. The user's own details
/// and memories do not count: the town they live in stands in both.
pub fn place_refusal(place: &str, outside: bool) -> Option<String> {
    let why = facts::plain("outgoing", private(&shown(place), outside)?);
    Some(facts::say("outgoing", "place", &[("why", why)]))
}

/// What a text holds that leaves this PC never, or not after text from `outside`.
fn private(text: &str, outside: bool) -> Option<&'static str> {
    if jarvis_secrets::held(text).is_some() {
        Some("secret")
    } else if !outside {
        None
    } else if email(text) {
        Some("email")
    } else if local_address(text) {
        // Before phone numbers: the digits of an IP address look like one.
        Some("address")
    } else {
        phone(text).then_some("phone")
    }
}

/// `text` as a reader sees it: look-alike forms are made one (a full-width digit is a digit), and
/// what does not show (a zero width space) is gone.
fn shown(text: &str) -> String {
    text.nfkc()
        .filter(|c| c.general_category() != GeneralCategory::Format)
        .collect()
}

/// A character of a word as Python counts them: a letter, a digit or another number, or `_`.
fn in_word(c: char) -> bool {
    c == '_'
        || matches!(
            c.general_category_group(),
            GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
        )
}

fn in_name(c: char) -> bool {
    in_word(c) || c == '-'
}

fn is_digit(c: char) -> bool {
    c.general_category() == GeneralCategory::DecimalNumber
}

fn email(text: &str) -> bool {
    text.match_indices('@').any(|(at, _)| {
        let before = text[..at].chars().next_back();
        let mut labels = text[at + 1..].split('.');
        let begins = |label: &str| label.starts_with(in_name);
        before.is_some_and(|c| in_name(c) || matches!(c, '.' | '+'))
            && labels
                .next()
                .is_some_and(|host| !host.is_empty() && host.chars().all(in_name))
            && labels.next().is_some_and(begins)
    })
}

/// Whether `text` names this PC or a network that is not public.
fn local_address(text: &str) -> bool {
    text.split(|c| !in_name(c) && c != '.').any(is_local_name)
        || text
            .split(|c| !is_digit(c) && c != '.')
            .map(|run| run.trim_end_matches('.'))
            .any(|run| run.parse().is_ok_and(|ip: Ipv4Addr| !is_public(ip.into())))
        || text
            .split(|c| !in_word(c) && c != ':')
            .filter(|run| *run != "::") // of C++, and of no address
            .any(|run| run.parse().is_ok_and(|ip: Ipv6Addr| !is_public(ip.into())))
}

/// Whether a run of letters, digits, `_`, `-` and dots begins with the name of a local host.
fn is_local_name(run: &str) -> bool {
    let labels: Vec<String> = run
        .split('.')
        .take_while(|label| !label.is_empty())
        .map(|label| label.chars().map(small).collect())
        .collect();
    labels.first().is_some_and(|label| label == "localhost")
        || FACTS.outgoing.local_names.iter().any(|name| {
            let name: Vec<_> = name.split('.').collect();
            labels
                .get(1..)
                .unwrap_or_default()
                .windows(name.len())
                .any(|part| part == name)
        })
}

/// The small letter of `c`, with an `i` for the ones Turkish has beside it.
fn small(c: char) -> char {
    match c {
        '\u{130}' | '\u{131}' => 'i',
        _ => c.to_lowercase().next().unwrap_or(c),
    }
}

/// Whether `text` holds a phone number: digits written as one.
///
/// With a leading plus, a dash, dot or bracket, in one run, or in groups split by spaces that start
/// with a trunk 0 ("020 7946 0958"). Numbers split by spaces alone that don't are years, sizes and
/// counts ("2024 2025 2026").
fn phone(text: &str) -> bool {
    let text: Vec<char> = text.chars().collect();
    let mut start = 0;
    while start < text.len() {
        let inside = start > 0 && (in_word(text[start - 1]) || text[start - 1] == '.');
        let Some(end) = number_end(&text, start).filter(|_| !inside) else {
            start += 1;
            continue;
        };
        let number = &text[start..end];
        if matches!(number[0], '+' | '(' | '0')
            || number.iter().any(|c| matches!(c, '.' | '-' | '(' | ')'))
            || !number.contains(&' ')
        {
            return true;
        }
        start = end;
    }
    false
}

/// Where the number that begins at `start` ends: after as many digits as a phone number may have,
/// and at the end of a word.
fn number_end(text: &[char], start: usize) -> Option<usize> {
    let mut at = start;
    for sign in ['+', '('] {
        at += usize::from(text.get(at) == Some(&sign));
    }
    let digits = &FACTS.outgoing.phone_digits;
    let (mut count, mut end) = (0, None);
    while count < digits.most && text.get(at).copied().is_some_and(is_digit) {
        count += 1;
        at += 1;
        if count >= digits.least && !text.get(at).copied().is_some_and(in_word) {
            end = Some(at);
        }
        let between = text[at..]
            .iter()
            .take(BETWEEN_DIGITS)
            .take_while(|c| matches!(c, ' ' | '.' | '(' | ')' | '-'));
        at += between.count();
    }
    end
}

/// The form values are compared in, as `jarvis.grounding.plain`: words of folded letters with one
/// space around each. Case, accents, punctuation and the start of a web address do not count.
fn plain(text: &str) -> String {
    let kept: String = text
        .nfkd()
        .filter_map(|c| {
            let dropped = matches!(
                c.general_category(),
                GeneralCategory::Format | GeneralCategory::Control
            ) || c.general_category_group() == GeneralCategoryGroup::Mark;
            if is_space(c) {
                Some(' ')
            } else {
                (!dropped).then_some(c)
            }
        })
        .collect();
    let folded = UniCase::unicode(kept).to_folded_case();
    let mut plain = String::with_capacity(folded.len() + 2);
    plain.push(' ');
    let (mut rest, mut before) = (folded.as_str(), None);
    while let Some(c) = rest.chars().next() {
        let taken = match before {
            Some(before) if in_word(before) => 0,
            _ => address_start(rest),
        };
        let next = if taken > 0 { ' ' } else { c };
        let taken = taken.max(c.len_utf8());
        if in_word(next) && next != '_' {
            plain.push(next);
        } else if !plain.ends_with(' ') {
            plain.push(' ');
        }
        before = rest[..taken].chars().next_back();
        rest = &rest[taken..];
    }
    if !plain.ends_with(' ') {
        plain.push(' ');
    }
    plain
}

/// How many bytes the start of a web address takes, with its scheme or as a bare `www.`.
fn address_start(text: &str) -> usize {
    let scheme = ["https://", "http://", "ftp://"]
        .into_iter()
        .find(|scheme| text.starts_with(scheme))
        .map_or(0, str::len);
    let www = "www.";
    scheme
        + if text[scheme..].starts_with(www) {
            www.len()
        } else {
            0
        }
}

/// Whether the plain `query` holds `detail` whole, or as many of its words in a row as tell it.
fn carries(query: &str, detail: &str) -> bool {
    let detail = plain(detail);
    let limits = &FACTS.outgoing.detail;
    if detail.trim().chars().count() < limits.characters {
        return false;
    }
    let words: Vec<_> = detail.split_whitespace().collect();
    query.contains(&detail)
        || words
            .windows(limits.words)
            .any(|run| query.contains(&format!(" {} ", run.join(" "))))
}

/// Whether the plain `query` repeats a run of `kept` that the user did not say.
fn quotes(query: &str, kept: &str, said: &str) -> bool {
    let kept = plain(kept);
    let ends = query.char_indices().map(|(at, _)| at).chain([query.len()]);
    let ends = ends.skip(FACTS.outgoing.quote_characters);
    query.char_indices().zip(ends).any(|((start, _), end)| {
        let run = &query[start..end];
        kept.contains(run) && !said.contains(run)
    })
}
