//! What a text holds that may not leave after text from outside: an e-mail address, a phone number,
//! an address of this PC or its networks, the user's own details, and a kept memory word for word.
use std::net::{Ipv4Addr, Ipv6Addr};

use unicase::UniCase;
use unicode_normalization::UnicodeNormalization as _;
use unicode_properties::{GeneralCategory, GeneralCategoryGroup, UnicodeGeneralCategory as _};

use crate::{
    FACTS, Measure,
    net::is_public,
    text::{in_name, in_word, is_digit, is_space},
};

/// The fewest and the most digits of a phone number.
const PHONE_DIGITS: (usize, usize) = {
    let digits = FACTS.at("phone_digits");
    (digits.at("least").whole(), digits.at("most").whole())
};
const LOCAL_NAMES: [&str; 4] = FACTS.at("local_names").list();
/// The fewest characters of a detail that tells who the user is, and as many of its words in a row
/// are it too.
const DETAIL_CHARACTERS: usize = FACTS.at("detail").at("characters").whole();
const DETAIL_WORDS: usize = FACTS.at("detail").at("words").whole();
/// The most characters in a row that may be those of a kept memory, in plain form.
const QUOTE_CHARACTERS: usize = FACTS.at("quote_characters").whole();
/// The most a separator between two digits of a phone number takes.
const BETWEEN_DIGITS: usize = 2;
/// The digits of a group in a large number.
const THOUSANDS: usize = 3;
/// The fewest colons of an IPv6 address.
const COLONS: usize = 2;
/// The most characters of an IPv6 address, with an IPv4 address at its end.
const LONGEST_IPV6: usize = 45;

/// The kind of private text that `texts`, the forms of one text, hold. A phone number is looked for
/// in `numbers`.
pub(crate) fn private(texts: &[String], numbers: &[String], by: &Measure) -> Option<&'static str> {
    if texts.iter().any(|text| email(text)) {
        return Some("email");
    }
    if texts.iter().any(|text| local_address(text)) {
        return Some("address");
    }
    if numbers.iter().any(|text| phone(text)) {
        return Some("phone");
    }
    if by.mine.is_empty() && by.kept.is_empty() {
        return None;
    }
    let texts: Vec<_> = texts.iter().map(|text| plain(text)).collect();
    let mut mine = by.mine.iter();
    if mine.any(|detail| texts.iter().any(|text| carries(text, detail))) {
        return Some("detail");
    }
    let said = plain(&by.said);
    let mut kept = by.kept.iter();
    kept.any(|kept| texts.iter().any(|text| quotes(text, kept, &said)))
        .then_some("quote")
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
/// counts ("2024 2025 2026"). One of those may stand before a phone number ("port 80 4155550134").
fn phone(text: &str) -> bool {
    let text = without_ipv4(text);
    let mut start = 0;
    while start < text.len() {
        let inside = start > 0 && (in_word(text[start - 1]) || text[start - 1] == '.');
        let Some(end) = number_end(&text, start).filter(|_| !inside) else {
            start += 1;
            continue;
        };
        if is_phone(&text[start..end]) {
            return true;
        }
        start = end;
    }
    false
}

fn is_phone(number: &[char]) -> bool {
    if number
        .iter()
        .any(|c| matches!(c, '+' | '.' | '-' | '(' | ')'))
    {
        return true;
    }
    let least = PHONE_DIGITS.0;
    let groups = number
        .split(|c| *c == ' ')
        .filter(|group| !group.is_empty());
    let groups: Vec<_> = groups.collect();
    groups.iter().any(|group| group.len() >= least)
        || (0..groups.len()).any(|start| {
            let rest = &groups[start..];
            // Groups of three behind another number are its thousands: "10 000 000 000".
            rest[0][0] == '0'
                && rest.iter().map(|group| group.len()).sum::<usize>() >= least
                && (start == 0 || rest.iter().any(|group| group.len() != THOUSANDS))
        })
}

/// `text` without its IPv4 addresses, whose digits look like a phone number's. Four numbers with a
/// leading 0, or behind the start of a phone number ("(030) 12.34.56.78"), are no address.
fn without_ipv4(text: &str) -> Vec<char> {
    let text: Vec<char> = text.chars().collect();
    let (mut left, mut at) = (Vec::with_capacity(text.len()), 0);
    for (start, end) in dotted(&text) {
        left.extend_from_slice(&text[at..start]);
        at = start;
        let numbers: String = text[start..end].iter().collect();
        if numbers.parse::<Ipv4Addr>().is_ok() && !is_dialled(&left) {
            left.push('\n');
            at = end;
        }
    }
    left.extend_from_slice(&text[at..]);
    left
}

/// Whether a text ends within a phone number that begins with a plus, a bracket or a trunk 0.
fn is_dialled(text: &[char]) -> bool {
    let goes_on = |c: char| is_digit(c) || matches!(c, ' ' | '(' | ')' | '.' | '-');
    let from = text.iter().rposition(|c| !goes_on(*c));
    (from.unwrap_or(0)..text.len()).any(|at| {
        let inside = at > 0 && (in_word(text[at - 1]) || text[at - 1] == '.');
        let digit_next = text.get(at + 1).copied().is_some_and(is_digit);
        !inside && (text[at] == '+' || matches!(text[at], '(' | '0') && digit_next)
    })
}

/// Where the number that begins at `start` ends: after as many digits as a phone number may have,
/// and at the end of a word.
fn number_end(text: &[char], start: usize) -> Option<usize> {
    let mut at = start;
    for sign in ['+', '('] {
        at += usize::from(text.get(at) == Some(&sign));
    }
    let (least, most) = PHONE_DIGITS;
    let (mut count, mut end) = (0, None);
    while count < most && text.get(at).copied().is_some_and(is_digit) {
        count += 1;
        at += 1;
        if count >= least && !text.get(at).copied().is_some_and(in_word) {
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
    if detail.trim().chars().count() < DETAIL_CHARACTERS {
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
    let ends = ends.skip(QUOTE_CHARACTERS);
    query.char_indices().zip(ends).any(|((start, _), end)| {
        let run = &query[start..end];
        kept.contains(run) && !said.contains(run)
    })
}
