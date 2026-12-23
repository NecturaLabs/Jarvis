//! What long-term memory keeps, refuses and takes for the same, by the rules the host has.
//!
//! The numbers, words and shapes are in `contracts/`, and `contracts/cases/memory.json` holds this
//! file and `jarvis/longterm/store.py` to the same answers.
use jarvis_contracts::{Json, LIMITS, MEMORY, TEXTS};
use jarvis_secrets::Held;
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
/// The words that say nothing, by the language of replies. English always counts.
const GRAMMAR: [(&str, &str); 5] = MEMORY.at("grammar").pairs();

static HIDDEN: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{C}\p{Z}]+").unwrap());
static WORD: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{L}\p{N}]+").unwrap());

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
    Some(match jarvis_secrets::held(text)? {
        Held::Credential => const { TEXT.at("credential").words() },
        Held::LongKey => const { TEXT.at("long_key").words() },
        Held::Card => const { TEXT.at("card").words() },
    })
}
