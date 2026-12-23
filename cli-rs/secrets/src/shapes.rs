//! What a text holds that is a secret by its shape: what is masked, a long key, a card number.
//!
//! `looks_secret` of `jarvis/longterm/store.py` is the same rule for the Python programs.
use crate::masked;
use regex::Regex;
use std::sync::LazyLock;

static LONG_KEY: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[A-Za-z0-9+/_=-]{32,}").unwrap());
static DIGITS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"-?\d(?:[ -]?\d)*-?").unwrap());
/// Fewest and most digits of a card number.
const CARD: (usize, usize) = (13, 19);

/// What makes a text look like it holds a secret.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Held {
    /// What is masked wherever text is shown: a key, a token or a password.
    Credential,
    /// A long unbroken run that mixes letters and digits.
    LongKey,
    /// A card number.
    Card,
}

/// Whether `text` looks like it holds a secret, by shape only.
pub fn held(text: &str) -> Option<Held> {
    if masked(text) != text {
        return Some(Held::Credential);
    }
    let mixed = |run: &str| {
        run.bytes().any(|c| c.is_ascii_digit()) && run.bytes().any(|c| c.is_ascii_alphabetic())
    };
    if LONG_KEY.find_iter(text).any(|run| mixed(run.as_str())) {
        return Some(Held::LongKey);
    }
    let mut runs = DIGITS.find_iter(text);
    runs.any(|run| has_card(run.as_str())).then_some(Held::Card)
}

/// Whether a run of digits, with at most one space or `-` between two, has a card's number in it.
///
/// Only whole groups between spaces make one, and no `-` may stand before or behind it. The longest
/// that fits is taken from each start.
fn has_card(run: &str) -> bool {
    let groups: Vec<_> = run.split(' ').collect();
    let mut start = 0;
    while start < groups.len() {
        let fits = (start + 1..=groups.len()).rev().find_map(|end| {
            let number = groups[start..end].concat();
            let digits = number.chars().filter(|c| *c != '-').count();
            let is_whole = !number.starts_with('-') && !number.ends_with('-');
            (is_whole && (CARD.0..=CARD.1).contains(&digits)).then_some((end, number))
        });
        let Some((end, number)) = fits else {
            start += 1;
            continue;
        };
        if is_card(&number) {
            return true;
        }
        start = end;
    }
    false
}

/// Whether the digits of `run` have a card's checksum.
fn is_card(run: &str) -> bool {
    let digits = run.chars().rev().filter(|c| *c != '-');
    let sum: u32 = digits
        .enumerate()
        .map(|(place, digit)| {
            let value = value(digit) * if place % 2 == 1 { 2 } else { 1 };
            if value > 9 { value - 9 } else { value }
        })
        .sum();
    sum.is_multiple_of(10)
}

/// What a digit is worth in any script: each has its ten in a row.
fn value(digit: char) -> u32 {
    static DIGIT: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"^\d$").unwrap());
    digit.to_digit(10).unwrap_or_else(|| {
        let is_digit = |c: &char| DIGIT.is_match(c.encode_utf8(&mut [0; 4]));
        let before = ('\0'..digit).rev().take_while(is_digit).count();
        (before % 10) as u32
    })
}
