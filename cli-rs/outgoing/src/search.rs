//! What a search, or a place that is looked up, may not carry off this PC (ADR 0009).
//!
//! The model writes it, so text from a page could have it put something private there, and the
//! public search engines keep what they are sent. A secret is always refused. Once text from outside
//! is in the request or the conversation it remembers, so are e-mail addresses, phone numbers, the
//! addresses of this PC and its networks, the user's own details, and a kept memory word for word.
//!
//! The content is checked, never how it was asked. `contracts/cases/outgoing.json` holds this and
//! `web/outgoing.py` to the same answers.
use std::net::{Ipv4Addr, Ipv6Addr};

use jarvis_contracts::Json;
use jarvis_secrets::held;
use unicase::UniCase;
use unicode_normalization::UnicodeNormalization as _;
use unicode_properties::{GeneralCategory, GeneralCategoryGroup, UnicodeGeneralCategory as _};

use crate::{
    FACTS, SAID,
    address::{decoded, exposes, holds_address},
    alike::with_alike,
    cut,
    public::is_public,
    shown,
    text::{in_name, in_word, is_digit, is_space},
};

/// The characters of the longest text that is looked at, as `shown` has it.
const SHOWN: usize = FACTS.at("shown_characters").whole();
const PHONE: Json = FACTS.at("phone_digits");
const LEAST_DIGITS: usize = PHONE.at("least").whole();
const MOST_DIGITS: usize = PHONE.at("most").whole();
/// The most a separator between two digits of a phone number takes.
const BETWEEN_DIGITS: usize = 2;
/// The dashes that are longer than a hyphen, and the minus.
const DASHES: [char; 4] = ['\u{2012}', '\u{2013}', '\u{2014}', '\u{2212}'];
/// The fewest characters of a detail that tells who the user is, and the words of a longer one.
const DETAIL: usize = FACTS.at("detail").at("characters").whole();
const DETAIL_WORDS: usize = FACTS.at("detail").at("words").whole();
/// The characters of a kept memory that may not be repeated.
const QUOTE: usize = FACTS.at("quote_characters").whole();
const LOCAL_NAMES: [&str; 4] = FACTS.at("local_names").list();
/// The fewest colons of an IPv6 address.
const COLONS: usize = 2;
/// The most characters of an IPv6 address, with an IPv4 address at its end.
const LONGEST_IPV6: usize = 45;

/// What a query is measured by.
#[derive(Clone, Copy, Debug, Default)]
pub struct Known<'a> {
    /// Whether text from outside is in the request or the conversation it remembers.
    pub outside: bool,
    /// The user's own details as they set them.
    pub mine: &'a [String],
    /// Memories that bear on the query.
    pub kept: &'a [String],
    /// The user's own words of the request.
    pub said: &'a str,
}

/// What the model is told instead of a search, unless the query may be sent. The words name the kind
/// of text, never the text.
pub fn search_refusal(query: &str, known: &Known<'_>) -> Option<String> {
    Some(const { SAID.at("search").words() }.replace("{why}", why(query, known)?))
}

/// The same for a place. The user's own details and memories do not count: the town they live in
/// stands in both.
pub fn place_refusal(place: &str, outside: bool) -> Option<String> {
    let known = Known {
        outside,
        ..Known::default()
    };
    Some(const { SAID.at("place").words() }.replace("{why}", why(place, &known)?))
}

/// Why `query` may not leave this PC.
pub fn why(query: &str, known: &Known<'_>) -> Option<&'static str> {
    let is_long = |text: &str| text.chars().count() > SHOWN;
    if is_long(query) {
        return Some(const { SAID.at("long").words() });
    }
    let forms = forms(query);
    let any = |found: &dyn Fn(&str) -> bool| forms.iter().any(|form| found(form));
    let said = |kind| SAID.at(kind).words();
    if any(&is_long) {
        return Some(said("long"));
    }
    let alike = with_alike(&forms);
    if alike.iter().any(|form| holds_secret(form)) {
        return Some(said("secret"));
    }
    if !known.outside {
        return None;
    }
    if alike.iter().any(|form| email(form)) {
        return Some(said("email"));
    }
    if alike.iter().any(|form| local_address(form)) {
        return Some(said("address"));
    }
    if any(&phone) {
        return Some(said("phone"));
    }
    let forms: Vec<_> = alike.iter().map(|form| plain(form)).collect();
    let any = |found: &dyn Fn(&str) -> bool| forms.iter().any(|form| found(form));
    if known
        .mine
        .iter()
        .any(|detail| any(&|form| carries(form, detail)))
    {
        return Some(said("detail"));
    }
    let own = plain(known.said);
    let quoted = |kept: &String| any(&|form| quotes(form, kept, &own));
    known.kept.iter().any(quoted).then(|| said("quote"))
}

/// Whether the audit log keeps `text` as a digest: it `is_address` and holds a secret, or it is words
/// that hold one, or an address with one.
pub fn hides(text: &str, is_address: bool) -> bool {
    if is_address {
        return exposes(text);
    }
    with_alike(&forms(text))
        .iter()
        .any(|form| holds_secret(form))
}

/// Whether words hold a secret, also one cut over several of them or in an address there.
fn holds_secret(text: &str) -> bool {
    held(text).is_some() || holds_address(text) || cut::key(text) || cut::card(text)
}

/// Each form of `shown`, and those behind its percent signs: a reader undoes them.
fn forms(text: &str) -> Vec<String> {
    let mut found: Vec<String> = vec![];
    let mut left = vec![text.to_owned()];
    while let Some(text) = left.pop() {
        for form in shown(&text) {
            if !found.contains(&form) {
                left.push(decoded(&form));
                found.push(form);
            }
        }
    }
    found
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
        || private_ipv4(&text.chars().collect::<Vec<_>>())
        || text
            .split(|c| !in_word(c) && !matches!(c, ':' | '.'))
            .any(private_ipv6)
}

/// Whether four numbers are an address that is not public, also as `010.0.0.1`.
fn private_ipv4(text: &[char]) -> bool {
    dotted(text).iter().any(|&(start, end)| {
        let numbers: String = text[start..end].iter().collect();
        let numbers: Vec<_> = numbers
            .split('.')
            .map(|number| match number.trim_start_matches('0') {
                "" => "0",
                number => number,
            })
            .collect();
        let address = numbers.join(".").parse();
        address.is_ok_and(|ip: Ipv4Addr| !is_public(ip.into()))
    })
}

/// Where four numbers of up to three digits stand with a dot between them, and no fifth beside them.
fn dotted(text: &[char]) -> Vec<(usize, usize)> {
    let digit = |at: usize| text.get(at).copied().is_some_and(is_digit);
    let dot = |at: usize| text.get(at) == Some(&'.');
    let number = |start: usize| {
        let end = (start..).find(|&at| !digit(at)).unwrap_or(start);
        (1..=3).contains(&(end - start)).then_some(end)
    };
    let four = |start: usize| {
        let mut end = number(start)?;
        for _ in 0..3 {
            end = number(end + 1).filter(|_| dot(end))?;
        }
        (!(dot(end) && digit(end + 1))).then_some(end)
    };
    let mut found = Vec::new();
    let mut start = 0;
    while start < text.len() {
        let inside =
            start > 0 && digit(start - 1) || start > 1 && dot(start - 1) && digit(start - 2);
        match four(start).filter(|_| !inside) {
            Some(end) => {
                found.push((start, end));
                start = end;
            }
            None => start += 1,
        }
    }
    found
}

/// Whether a run of words, colons and dots holds an address that is not public. A word and a colon may
/// stand before it (`ip:fe80::1`) and a colon behind it, as in a log.
fn private_ipv6(run: &str) -> bool {
    if run.matches(':').count() < COLONS {
        return false;
    }
    let ends = run.match_indices([':', '.', '_']).map(|(at, _)| at);
    let ends: Vec<_> = ends.chain([run.len()]).collect();
    let mut after = 0;
    for start in [0].into_iter().chain(ends.iter().map(|end| end + 1)) {
        if start < after || start > run.len() {
            continue;
        }
        // An address has one byte to a character, and what has more is none.
        let whole = ends.iter().rev();
        let whole = whole.filter(|&&end| start < end && end <= start + LONGEST_IPV6);
        let Some((end, address)) = whole
            .filter_map(|&end| Some((end, ipv6(&run[start..end])?)))
            .next()
        else {
            continue;
        };
        if !is_public(address.into()) {
            return true;
        }
        if is_given_out(address) {
            after = end;
        }
    }
    false
}

/// An address, but for `::add` and `::`, which are of C++ or CSS. Of those that begin so, only `::1`
/// is used.
fn ipv6(text: &str) -> Option<Ipv6Addr> {
    let address: Ipv6Addr = text.parse().ok()?;
    let is_word = address.to_bits() >> 32 == 0 && address != Ipv6Addr::LOCALHOST;
    (!is_word).then_some(address)
}

/// Whether addresses like it are given out. One that is, is read whole; the first group of another may
/// be a word.
fn is_given_out(address: Ipv6Addr) -> bool {
    let groups = address.segments();
    groups[0] >> 13 == 1 || groups[..6] == [0x64, 0xff9b, 0, 0, 0, 0]
}

/// Whether a run of letters, digits, `_`, `-` and dots begins with the name of a local host.
fn is_local_name(run: &str) -> bool {
    let labels: Vec<String> = run
        .split('.')
        .take_while(|label| !label.is_empty())
        .map(|label| label.chars().map(small).collect())
        .collect();
    labels.first().is_some_and(|label| label == "localhost")
        || LOCAL_NAMES.iter().any(|name| {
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
/// counts ("2024 2025 2026"). With the longer dashes it has to start with a plus or a 0: ranges of
/// years and prices are written with them.
fn phone(text: &str) -> bool {
    let is_phone = |number: &[char]| {
        number[0] == '0'
            || number
                .iter()
                .any(|c| matches!(c, '+' | '.' | '-' | '(' | ')'))
            || !number.contains(&' ')
    };
    let begins = |number: &[char]| {
        let first = number.iter().find(|&&c| c != '(');
        matches!(first, Some('+' | '0'))
    };
    has_number(text, is_phone)
        || text.contains(DASHES) && has_number(&text.replace(DASHES, "-"), begins)
}

/// Whether one of the runs of digits that are as long as a phone number is one.
fn has_number(text: &str, is_phone: impl Fn(&[char]) -> bool) -> bool {
    let text: Vec<char> = text.chars().collect();
    let mut start = 0;
    while start < text.len() {
        let inside = start > 0 && (in_word(text[start - 1]) || text[start - 1] == '.');
        let Some(end) = number_end(&text, start).filter(|_| !inside) else {
            start += 1;
            continue;
        };
        if is_phone(&text[start..end]) && !is_public_number(&text, start, end) {
            return true;
        }
        start = end;
    }
    false
}

/// Whether the digits at `start` are an address on the internet, or the number of a paper at arXiv
/// (`2412.12345`): the year, the month and a count. Nothing stands behind either that may belong to it.
fn is_public_number(text: &[char], start: usize, end: usize) -> bool {
    let written: String = text[start..end].iter().collect();
    if let Ok(ip) = written.parse::<Ipv4Addr>() {
        return is_public(ip.into()) && dotted(text).contains(&(start, end));
    }
    let Some((when, count)) = written.split_once('.') else {
        return false;
    };
    let is_month = |month: &str| matches!(month.parse(), Ok(1..=12));
    let is_ascii = |part: &str| part.bytes().all(|b| b.is_ascii_digit());
    let goes_on = text.get(end) == Some(&'.') && text.get(end + 1).copied().is_some_and(is_digit);
    when.len() == 4
        && matches!(count.len(), 4 | 5)
        && is_ascii(when)
        && is_ascii(count)
        && is_month(&when[2..])
        && !goes_on
}

/// Where the number that begins at `start` ends: after as many digits as a phone number may have,
/// and at the end of a word.
fn number_end(text: &[char], start: usize) -> Option<usize> {
    let mut at = start;
    for sign in ['+', '('] {
        at += usize::from(text.get(at) == Some(&sign));
    }
    let (mut count, mut end) = (0, None);
    while count < MOST_DIGITS && text.get(at).copied().is_some_and(is_digit) {
        count += 1;
        at += 1;
        if count >= LEAST_DIGITS && !text.get(at).copied().is_some_and(in_word) {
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
    if detail.trim().chars().count() < DETAIL {
        return false;
    }
    let words: Vec<_> = detail.split_whitespace().collect();
    query.contains(&detail)
        || words
            .windows(DETAIL_WORDS)
            .any(|run| query.contains(&format!(" {} ", run.join(" "))))
}

/// Whether the plain `query` repeats a run of `kept` that the user did not say.
fn quotes(query: &str, kept: &str, said: &str) -> bool {
    let kept = plain(kept);
    let ends = query.char_indices().map(|(at, _)| at).chain([query.len()]);
    let ends = ends.skip(QUOTE);
    query.char_indices().zip(ends).any(|((start, _), end)| {
        let run = &query[start..end];
        kept.contains(run) && !said.contains(run)
    })
}
