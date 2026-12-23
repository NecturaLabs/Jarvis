//! The languages Jarvis speaks, and whether words name one (`jarvis/speechlang.py`).

use std::{collections::HashMap, sync::LazyLock};

use jarvis_system::names::folded;
use serde::Deserialize;
use unicode_normalization::{UnicodeNormalization as _, char::canonical_combining_class};
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

static LISTED: LazyLock<Listed> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/languages.json"))
        .expect("contracts/languages.json holds the languages that Jarvis speaks")
});
/// The first letter that no Latin alphabet has.
const AFTER_LATIN: char = '\u{250}';

#[derive(Deserialize)]
struct Listed {
    spoken: HashMap<String, Language>,
}

#[derive(Deserialize)]
struct Language {
    name: String,
    /// What names it, in English and in the language itself.
    called: Vec<String>,
}

pub fn knows(code: &str) -> bool {
    LISTED.spoken.contains_key(code)
}

/// The name of a language, "English" for every code that is none of these.
pub fn name(code: &str) -> &'static str {
    let known = LISTED.spoken.get(code);
    known.map_or("English", |language| &language.name)
}

/// Whether `words` name the language `code`: in English, in the language itself, or by its code.
///
/// A name in Latin letters counts as a word of its own, with its accents or without them. One in
/// another script counts anywhere, as Japanese and Chinese put no spaces between words. The code
/// counts in capitals: in small letters "it" and "hi" are English words.
pub fn is_named(words: &str, code: &str) -> bool {
    let Some(language) = LISTED.spoken.get(code) else {
        return false;
    };
    let (plain_words, folded_words) = (plain(words), one_form(words));
    let is_said = |name: &String| {
        if name.chars().all(|letter| letter < AFTER_LATIN) {
            stands_alone(&plain_words, &plain(name), in_word)
        } else {
            folded_words.contains(&one_form(name))
        }
    };
    let in_code = |letter| in_word(letter) || letter == '-';
    language.called.iter().any(is_said) || stands_alone(words, &code.to_uppercase(), in_code)
}

/// In small letters, each written one way.
fn one_form(text: &str) -> String {
    folded(text).nfc().collect()
}

/// The same without accents.
fn plain(text: &str) -> String {
    let folded = folded(text);
    let letters = folded.nfkd();
    letters
        .filter(|&letter| canonical_combining_class(letter) == 0)
        .nfc()
        .collect()
}

/// What `\w` is in a regular expression of Python's.
fn in_word(letter: char) -> bool {
    use GeneralCategoryGroup::{Letter, Number};
    letter == '_' || matches!(letter.general_category_group(), Letter | Number)
}

/// Whether `text` has `word` with nothing that belongs to a word beside it.
fn stands_alone(text: &str, word: &str, belongs: impl Fn(char) -> bool) -> bool {
    text.match_indices(word).any(|(at, _)| {
        let (before, after) = (&text[..at], &text[at + word.len()..]);
        !before.chars().next_back().is_some_and(&belongs)
            && !after.chars().next().is_some_and(&belongs)
    })
}
