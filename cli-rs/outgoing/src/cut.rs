//! A key or a card's number that is cut over several words of a query.
use std::sync::LazyLock;

use jarvis_contracts::MEMORY;
use regex::Regex;

use crate::{
    address::{is_card, is_turn, with_plain_digits},
    text::{in_word, is_space},
};

/// How a card number is written: the digits of each group.
const SHAPES: [&str; 4] = MEMORY.at("secret").at("card_groups").list();
/// The most signs between two groups.
const SIGNS: usize = 3;
/// The characters of a key's code that are looked at.
const CODE: usize = 20;
/// How often they change at least. More behind `sk-`, which names things too.
const TURNS: usize = 3;
const TURNS_OF_SK: usize = 5;
/// How a Slack token goes on.
const SLACK_DIGITS: usize = 8;

/// A known key's beginning, with the words behind it as in `sk-proj-`.
static BEGINS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new("^(?:sk-|(?i-u:gh[pousr]_|github_pat_|xox[abprs]-))(?:[a-z]+[0-9]{0,2}[_-])*")
        .unwrap()
});
static KEY_ID: LazyLock<Regex> = LazyLock::new(|| Regex::new("^AKIA([0-9A-Z]{16})").unwrap());
/// `learn` behind `sk-`.
static PLAIN: LazyLock<Regex> =
    LazyLock::new(|| Regex::new("^(?:[A-Z]?[a-z]{3,}|[A-Z]{4,})$").unwrap());

/// Whether a card's number is in a query, in groups as cards have them with a sign between two.
///
/// With commas or words there it passes: lists of model numbers look so, and one in ten of them would
/// be a card's.
pub(crate) fn card(text: &str) -> bool {
    let text = with_plain_digits(text);
    let mut runs: Vec<Vec<&str>> = vec![vec![]];
    let mut rest = text.as_str();
    while let Some(start) = rest.find(|c: char| c.is_ascii_digit()) {
        if !is_sign(&rest[..start]) {
            runs.push(vec![]);
        }
        let number = &rest[start..];
        let end = number.find(|c: char| !c.is_ascii_digit());
        let (group, after) = number.split_at(end.unwrap_or(number.len()));
        if let Some(run) = runs.last_mut() {
            run.push(group);
        }
        rest = after;
    }
    SHAPES.iter().any(|shape| {
        let sizes: Vec<usize> = shape.split(' ').filter_map(|n| n.parse().ok()).collect();
        let is_one = |part: &[&str]| {
            part.iter()
                .map(|group| group.len())
                .eq(sizes.iter().copied())
                && is_card(&part.concat())
        };
        runs.iter().any(|run| run.windows(sizes.len()).any(is_one))
    })
}

/// Whether nothing but a few signs stands between two numbers, with a blank beside them or not. A
/// comma is of a list.
fn is_sign(gap: &str) -> bool {
    let gap = gap.strip_prefix(' ').unwrap_or(gap);
    let gap = gap.strip_suffix(' ').unwrap_or(gap);
    let is_sign = |c| c == '_' || !in_word(c) && !is_space(c) && !matches!(c, ',' | ';');
    (1..=SIGNS).contains(&gap.chars().count()) && gap.chars().all(is_sign)
}

/// Whether a key whose beginning is known is cut over several words of a query.
///
/// The words are joined. Only changes within one count, or between two of a single character: the code
/// of a key has many, and "sk-learn 1.8 py312" few. A code without such a beginning is not told from
/// part numbers.
pub(crate) fn key(text: &str) -> bool {
    let pieces: Vec<&str> = text
        .split(|c: char| !(c.is_ascii_alphanumeric() || matches!(c, '_' | '-')))
        .filter(|piece| !piece.is_empty())
        .collect();
    let joined = pieces.concat();
    // Where each piece ends, and whether a change counts between a character and the one before it.
    let mut ends = Vec::with_capacity(pieces.len());
    let mut turns = Vec::with_capacity(joined.len());
    let mut last = "";
    for piece in &pieces {
        turns.push(last.len() == 1 && piece.len() == 1);
        turns.resize(turns.len() + piece.len() - 1, true);
        ends.push(turns.len());
        last = piece;
    }
    let bytes = joined.as_bytes();
    for at in 1..bytes.len() {
        turns[at] &= is_turn(bytes[at - 1], bytes[at]);
    }
    pieces.iter().zip(&ends).any(|(piece, end)| {
        let rest = &joined[end - piece.len()..];
        if let Some(id) = KEY_ID.captures(rest)
            && id[1].contains(|c: char| c.is_ascii_digit())
        {
            return true;
        }
        let Some(begins) = BEGINS.find(rest) else {
            return false;
        };
        let start = end - piece.len() + begins.end();
        let Some(code) = joined.get(start..start + CODE) else {
            return false;
        };
        let first = ends[ends.partition_point(|&end| end <= start)];
        if PLAIN.is_match(&joined[start..first]) {
            return false;
        }
        let changes = turns[start + 1..start + CODE].iter().filter(|&&one| one);
        let fewest = if rest.starts_with('s') {
            TURNS_OF_SK
        } else {
            TURNS
        };
        changes.count() >= fewest
            || rest.starts_with(['x', 'X'])
                && code.bytes().take(SLACK_DIGITS).all(|c| c.is_ascii_digit())
    })
}
