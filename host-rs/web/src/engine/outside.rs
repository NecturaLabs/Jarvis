//! Which hosts a command may not reach: those only outside text named (ADR 0067).
//! `webchat/outside_host.py` in Rust.
//!
//! A page Jarvis reads can ask the model to send the workspace's files to a place the page chose.
//! Every connection of a command goes through a proxy that asks here before it dials. How the
//! command was written does not matter, and the rest of the command keeps the network.
//!
//! Not recognized: a host the page spells in a way its text does not show, such as "collect dot
//! example", and one named only inside an encrypted request to a host that is open.

use std::net::{IpAddr, Ipv4Addr};

use jarvis_contracts::Json;

/// Public code that builds and installs read from. Pages name these hosts all the time, and whoever
/// publishes there does not see who asks. Go's proxy is the exception: it fetches a module from the
/// host its path names.
const PUBLIC_CODE: [&str; 16] = Json::new(include_str!("../../../../contracts/web.json"))
    .at("public_code")
    .list();
/// How far back a label is looked at.
const LONGEST_LABEL: usize = 80;

/// How outside text names this host, unless the user did too.
pub fn named_outside<'a>(
    host: &str,
    user: &str,
    outside: impl IntoIterator<Item = &'a str>,
) -> Option<String> {
    let spelled = spellings(host);
    let is_public = spelled.iter().any(|host| PUBLIC_CODE.contains(&&**host));
    if is_public || named(user, &spelled).is_some() {
        return None;
    }
    outside.into_iter().find_map(|text| named(text, &spelled))
}

/// The address a host is, in any form a connection accepts (`0x5db8d822`).
fn address(host: &str) -> Option<IpAddr> {
    host.parse()
        .map(|address: IpAddr| address.to_canonical())
        .ok()
        .or_else(|| number(host).map(|number| Ipv4Addr::from(number).into()))
}

/// An IPv4 address as the C library reads it: one to four numbers, each decimal, octal or
/// hexadecimal, and the last one filling what is left.
fn number(host: &str) -> Option<u32> {
    let read = |part: &str| {
        let hex = part.strip_prefix("0x").or_else(|| part.strip_prefix("0X"));
        let (digits, base) = match hex {
            Some(digits) => (digits, 16),
            None if part.len() > 1 && part.starts_with('0') => (part, 8),
            None => (part, 10),
        };
        let is_plain = digits.bytes().all(|byte| byte.is_ascii_alphanumeric());
        is_plain
            .then(|| u32::from_str_radix(digits, base).ok())
            .flatten()
    };
    let parts: Vec<u32> = host.split('.').map(read).collect::<Option<_>>()?;
    let (last, first) = parts.split_last()?;
    if first.len() > 3 || first.iter().any(|part| *part > 255) {
        return None;
    }
    let start = first
        .iter()
        .fold(0_u64, |sum, part| sum << 8 | u64::from(*part));
    let left = 32 - 8 * u32::try_from(first.len()).ok()?;
    (u64::from(*last) < 1 << left)
        .then(|| u32::try_from(start << left | u64::from(*last)).ok())
        .flatten()
}

/// A host as it is contacted and as a text may write it.
fn spellings(host: &str) -> Vec<String> {
    let host = host.trim_end_matches('.').to_lowercase();
    match address(&host) {
        Some(IpAddr::V4(address)) => {
            let number = address.to_bits();
            let all = [
                address.to_string(),
                number.to_string(),
                format!("{number:#x}"),
            ];
            [host].into_iter().chain(all).collect()
        }
        Some(IpAddr::V6(address)) => {
            let number = address.to_bits();
            let whole = address.segments().map(|part| format!("{part:04x}"));
            let all = [address.to_string(), whole.join(":"), number.to_string()];
            let all = all.into_iter().chain([format!("{number:#x}")]);
            [host].into_iter().chain(all).collect()
        }
        None => {
            let (shown, read) = idna::domain_to_unicode(&host);
            let shown = read.is_ok().then_some(shown).filter(|shown| *shown != host);
            [host].into_iter().chain(shown).collect()
        }
    }
}

/// One letter without its case, so that a text and its folded letters stand at the same places.
fn folded(letter: char) -> char {
    if letter.is_ascii() {
        return letter.to_ascii_lowercase();
    }
    let upper = letter.to_uppercase().next().unwrap_or(letter);
    upper.to_lowercase().next().unwrap_or(upper)
}

fn in_label(letter: char) -> bool {
    letter.is_ascii_alphanumeric() || letter == '-'
}

/// Whether the domain at `start` is the end of another host's name, as in `blog.example.org`.
///
/// That names its own domain, but not every other host of it. A place left open does:
/// `*.example.org`, `<project>.example.org`, `$DATA.example.org` or `YOUR_ID.example.org`.
fn is_under_a_host(text: &[char], start: usize) -> bool {
    let Some(dot) = start.checked_sub(1).filter(|at| text[*at] == '.') else {
        return false;
    };
    let from = start.saturating_sub(LONGEST_LABEL).min(dot);
    let label = text[from..dot]
        .iter()
        .rev()
        .take_while(|letter| in_label(**letter) || "_$%{}<>()*".contains(**letter));
    let label: Vec<char> = label.copied().collect();
    !label.is_empty() && label.into_iter().all(in_label)
}

/// How a text names a host, a part of it, or a domain it belongs to.
///
/// The text is searched once for the last label, and read backwards from there: a page may be long,
/// and so may a host.
fn named(text: &str, spelled: &[String]) -> Option<String> {
    let text: Vec<char> = text.chars().collect();
    let plain: Vec<char> = text.iter().copied().map(folded).collect();
    spelled.iter().find_map(|host| {
        let labels: Vec<Vec<char>> = host
            .split('.')
            .map(|label| label.chars().map(folded).collect())
            .collect();
        let whole = address(host).is_some();
        let longest = longest_named(&text, &plain, &labels, whole)?;
        let from = host.split('.').skip(longest);
        Some(from.collect::<Vec<_>>().join("."))
    })
}

/// With which label of the host the longest domain begins that the text names.
fn longest_named(
    text: &[char],
    plain: &[char],
    labels: &[Vec<char>],
    whole: bool,
) -> Option<usize> {
    let last = labels.last().filter(|last| !last.is_empty())?;
    let mut longest = labels.len();
    let mut at = 0;
    while longest > 0 && at + last.len() <= plain.len() {
        let end = at + last.len();
        let goes_on = plain.get(end).is_some_and(|letter| in_label(*letter));
        if plain[at..end] != last[..] || goes_on {
            at += 1;
            continue;
        }
        at = end;
        // Each domain that ends here, the shortest first.
        let mut end = end;
        for (first, label) in labels.iter().enumerate().rev() {
            let Some(start) = end.checked_sub(label.len()) else {
                break;
            };
            if plain[start..end] != label[..] {
                break;
            }
            // An address counts whole, and the end of all names (`.org`) names nobody.
            let counts = if whole {
                first == 0
            } else {
                first + 1 < labels.len()
            };
            let begins = start == 0 || !in_label(plain[start - 1]);
            if first < longest && counts && begins && (first == 0 || !is_under_a_host(text, start))
            {
                longest = first;
            }
            if start == 0 || text[start - 1] != '.' {
                break;
            }
            end = start - 1;
        }
    }
    (longest < labels.len()).then_some(longest)
}

#[cfg(test)]
mod tests {
    use std::time::{Duration, Instant};

    use anyhow::Context as _;
    use serde_json::{Value, json};

    use super::*;

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");

    /// `tests/test_webchat_engine_cases.py` holds Python to the same.
    #[test]
    fn a_host_only_outside_text_named_is_told_as_in_python() -> anyhow::Result<()> {
        let cases: Value = serde_json::from_str(CASES)?;
        let cases = cases["named_outside"].as_array().context("no cases")?;
        assert!(!cases.is_empty());
        for case in cases {
            let [host, user, outside] =
                ["host", "user", "outside"].map(|name| case[name].as_str().unwrap_or_default());
            let told = named_outside(host, user, [outside]);
            assert_eq!(json!(told), case["told"], "{case}");
        }
        Ok(())
    }

    #[test]
    fn the_longest_host_is_checked_quickly_against_a_long_page() {
        let host = format!("{}example", "a.".repeat(122));
        let began = Instant::now();
        for (page, is_named) in [
            ("a.".repeat(100_000), false),
            ("example".repeat(30_000), false),
            (format!("{host} {}", "a.".repeat(100_000)), true),
        ] {
            assert_eq!(
                named_outside(&host, "Set it up.", [&*page]).is_some(),
                is_named
            );
        }
        assert!(began.elapsed() < Duration::from_secs(5));
    }
}
