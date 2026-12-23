//! What long-term memory keeps, refuses and takes for the same, by the rules the host has.
//!
//! The numbers, words and shapes are in `contracts/`, and `contracts/cases/memory.json` holds this
//! file and `jarvis/longterm/store.py` to the same answers.
use jarvis_contracts::{Json, LIMITS, MEMORY, TEXTS};
use regex::Regex;
use std::sync::LazyLock;
use unicase::UniCase;
use unicode_normalization::UnicodeNormalization;

const LIMIT: Json = LIMITS.at("memory");
const TEXT: Json = TEXTS.at("memory");
/// Characters a memory may take.
const CHARACTERS: usize = LIMIT.at("characters").whole();
/// Topics a memory may have, and the characters of one.
const TOPICS: usize = LIMIT.at("topics").whole();
const TOPIC: usize = LIMIT.at("topic_characters").whole();
/// How many memories a store keeps.
pub const KEPT: usize = LIMIT.at("kept").whole();
/// How many memories the best of a search reaches.
pub const SEARCH_DEPTH: usize = MEMORY.at("search_depth").whole();
/// Days of use kept for a memory, the newest.
pub const DAYS_OF_USE: usize = MEMORY.at("days_of_use").whole();
/// Seconds to wait for another process that has the file.
pub const LOCK_WAIT_S: u64 = MEMORY.at("lock_wait_s").whole() as u64;
/// Fewest and most digits of a card number.
const CARD: (usize, usize) = {
    let digits = MEMORY.at("secret").at("card_digits");
    (digits.at("least").whole(), digits.at("most").whole())
};
/// How a card number is written: the digits of each group.
const CARD_GROUPS: [&str; 4] = MEMORY.at("secret").at("card_groups").list();
/// The words that say nothing, by the language of replies. English always counts.
const GRAMMAR: [(&str, &str); 5] = MEMORY.at("grammar").pairs();

static HIDDEN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{C}\p{Z}]+").unwrap());
static WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{L}\p{N}]+").unwrap());
static LONG_KEY: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(const { MEMORY.at("secret").at("long_key").words() }).unwrap());
static CARD_BEGINS: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(const { MEMORY.at("secret").at("card_begins").words() }).unwrap());
static DIGITS: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"-?\d(?:[ -]?\d)*-?").unwrap());

/// Whether `word`, as the index keeps it, says nothing about what a text is about when replies are in
/// `language`.
pub fn is_grammar(word: &str, language: &str) -> bool {
    GRAMMAR
        .iter()
        .filter(|(code, _)| *code == "en" || *code == language)
        .any(|(_, words)| words.split(' ').any(|known| known == word))
}

/// `text` as one line of printable words, or why it is too long.
pub fn one_line(text: &str, most: usize) -> Result<String, String> {
    let line = HIDDEN.replace_all(text, " ").trim().to_owned();
    if line.chars().count() > most {
        let said = const { TEXT.at("too_long").words() };
        return Err(said.replace("{characters}", &most.to_string()));
    }
    Ok(line)
}

/// Whether a text says anything: signs alone do not.
pub fn has_words(text: &str) -> bool {
    WORD.is_match(text)
}

/// The line a memory is kept as, or why it is not kept.
pub fn line(text: &str) -> Result<String, String> {
    let line = one_line(text, CHARACTERS)?;
    if !has_words(&line) {
        return Err(const { TEXT.at("no_words").words() }.to_owned());
    }
    Ok(line)
}

/// The topics kept of the ones given, each once, or why one is not kept.
pub fn topics<'a>(given: impl Iterator<Item = &'a str>) -> Result<Vec<String>, String> {
    let mut kept = Vec::new();
    for topic in given.take(TOPICS) {
        let topic = one_line(topic, TOPIC)?;
        if !topic.is_empty() && !kept.contains(&topic) {
            kept.push(topic);
        }
    }
    Ok(kept)
}

/// The form two texts share when they say the same in other case or punctuation.
pub fn same(text: &str) -> String {
    let folded = UniCase::unicode(text.nfkc().collect::<String>()).to_folded_case();
    WORD.find_iter(&folded)
        .map(|word| word.as_str())
        .collect::<Vec<_>>()
        .join(" ")
}

/// Why `text` looks like it holds a secret, by shape only.
pub fn secret(text: &str) -> Option<&'static str> {
    if jarvis_secrets::masked(text) != text {
        return Some(const { TEXT.at("credential").words() });
    }
    let mixed = |run: &str| {
        run.bytes().any(|c| c.is_ascii_digit()) && run.bytes().any(|c| c.is_ascii_alphabetic())
    };
    if LONG_KEY.find_iter(text).any(|run| mixed(run.as_str())) {
        return Some(const { TEXT.at("long_key").words() });
    }
    DIGITS
        .find_iter(text)
        .flat_map(|run| numbers(run.as_str()))
        .any(|number| is_card(&number))
        .then_some(const { TEXT.at("card").words() })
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
        let fits = (start + 1..=spaced.len()).rev().find_map(|end| {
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
