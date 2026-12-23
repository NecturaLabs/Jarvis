//! What a text holds that is a secret by its shape: what is masked, a long key, a card number.
//!
//! The shapes are in `contracts/memory.json`, and `contracts/cases/memory.json` holds this and
//! `jarvis/longterm/store.py` to the same answers.
use crate::masked;
use jarvis_contracts::{Json, MEMORY};
use regex::Regex;
use std::sync::LazyLock;

const SHAPES: Json = MEMORY.at("secret");
/// Fewest and most digits of a card number.
const CARD: (usize, usize) = {
    let digits = SHAPES.at("card_digits");
    (digits.at("least").whole(), digits.at("most").whole())
};
/// How a card number is written: the digits of each group.
const CARD_GROUPS: [&str; 4] = SHAPES.at("card_groups").list();

static LONG_KEY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(const { SHAPES.at("long_key").words() }).unwrap());
static CARD_BEGINS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(const { SHAPES.at("card_begins").words() }).unwrap());
static DIGITS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"-?\d(?:[ -]?\d)*-?").unwrap());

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
    DIGITS
        .find_iter(text)
        .flat_map(|run| numbers(run.as_str()))
        .any(|number| is_card(&number))
        .then_some(Held::Card)
}

/// The digits of each part of `run` that could be one card number, of any length.
///
/// `run` is digits with at most one space or `-` between two, and maybe a `-` at either end. The
/// parts are its digits cut at the most a card has, as many whole groups between spaces as fit one
/// card (from the start, and on after them), each group alone, and groups as cards are written
/// ("gate 5 4111 1111 1111 1111").
fn numbers(run: &str) -> Vec<Vec<char>> {
    let (least, most) = CARD;
    let digits = |part: &str| -> Vec<char> { part.chars().filter(|c| c.is_numeric()).collect() };
    let mut found: Vec<_> = digits(run).chunks(most).map(<[char]>::to_vec).collect();
    let spaced: Vec<_> = run.split(' ').collect();
    let mut start = 0;
    while start < spaced.len() {
        let last = spaced.len().min(start + most); // each group has a digit
        let fits = (start + 1..=last).rev().find_map(|end| {
            let part = spaced[start..end].join(" ");
            let number = digits(&part);
            ((least..=most).contains(&number.len()) && part.trim_matches('-') == part)
                .then_some((end, number))
        });
        start = match fits {
            Some((end, number)) => {
                found.push(number);
                end
            }
            None => start + 1,
        };
    }
    let groups: Vec<_> = run.split([' ', '-']).map(digits).collect();
    for shape in CARD_GROUPS {
        let sizes: Vec<_> = shape
            .split(' ')
            .map(|size| size.parse::<usize>().unwrap())
            .collect();
        found.extend(
            groups
                .windows(sizes.len())
                .filter(|part| part.iter().map(Vec::len).eq(sizes.iter().copied()))
                .map(<[_]>::concat),
        );
    }
    found.extend(groups);
    found
}

/// Whether `number` has a card's length, beginning and checksum; of another script, the length.
fn is_card(number: &[char]) -> bool {
    let sum = number
        .iter()
        .rev()
        .enumerate()
        .try_fold(0, |sum, (place, digit)| {
            let value = digit.to_digit(10)? * if place % 2 == 1 { 2 } else { 1 };
            Some(sum + if value > 9 { value - 9 } else { value })
        });
    let begins = || CARD_BEGINS.is_match(&number.iter().take(2).collect::<String>());
    (CARD.0..=CARD.1).contains(&number.len()) && sum.is_none_or(|sum| sum % 10 == 0 && begins())
}
