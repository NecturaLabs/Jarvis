//! The form values are compared in.

use std::{ops::Range, sync::LazyLock};

use regex::Regex;
use unicode_normalization::UnicodeNormalization as _;

use crate::Side;

static DROPPED: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[\p{M}\p{Cf}\p{Cc}]").expect("a pattern"));
/// What an address begins with, at the start of a word.
static SCHEME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b(?:https?|ftp)://(?:www\.)?|\bwww\.").expect("a pattern"));
/// The same wherever it stands, as Python counts other signs as part of a word.
#[cfg(feature = "host")]
static ANY_SCHEME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)(?:https?|ftp)://(?:www\.)?|www\.").expect("a pattern"));

/// Whether a character ends a word as a space does. Python counts four separator controls too.
pub fn is_space(side: Side, c: char) -> bool {
    c.is_whitespace()
        || match side {
            Side::Client => false,
            #[cfg(feature = "host")]
            Side::Host => ('\u{1c}'..='\u{1f}').contains(&c),
        }
}

/// `text.split()`.
pub fn split(side: Side, text: &str) -> impl Iterator<Item = &str> {
    let words = text.split(move |c| is_space(side, c));
    words.filter(|word| !word.is_empty())
}

/// Whether a character is part of a word.
pub fn is_letter(side: Side, c: char) -> bool {
    match side {
        Side::Client => c.is_alphanumeric(),
        #[cfg(feature = "host")]
        Side::Host => {
            use unicode_properties::{GeneralCategoryGroup as Group, UnicodeGeneralCategory as _};
            c.is_ascii_alphanumeric()
                || !c.is_ascii()
                    && matches!(c.general_category_group(), Group::Letter | Group::Number)
        }
    }
}

/// The text with look-alike forms made one, in small letters, and without marks and controls.
fn folded(side: Side, text: &str) -> String {
    if text.is_ascii() {
        let mut kept = String::with_capacity(text.len());
        let drop = |c: &char| !c.is_ascii_control();
        let read = text
            .chars()
            .map(|c| if is_space(side, c) { ' ' } else { c });
        kept.extend(read.filter(drop).map(|c| c.to_ascii_lowercase()));
        return kept;
    }
    let read = text.nfkd().map(|c| if is_space(side, c) { ' ' } else { c });
    let read: String = read.collect();
    let read = DROPPED.replace_all(&read, "");
    match side {
        Side::Client => read.to_lowercase().replace('ß', "ss").replace('ς', "σ"),
        #[cfg(feature = "host")]
        Side::Host => caseless::default_case_fold_str(&read),
    }
}

/// Where the next beginning of an address is, from `at` on.
fn scheme(side: Side, folded: &str, at: usize) -> Option<Range<usize>> {
    match side {
        Side::Client => SCHEME.find_at(folded, at).map(|found| found.range()),
        #[cfg(feature = "host")]
        Side::Host => {
            let mut at = at;
            loop {
                let found = ANY_SCHEME.find_at(folded, at)?;
                let before = folded[..found.start()].chars().next_back();
                if !before.is_some_and(|c| is_letter(side, c) || c == '_') {
                    return Some(found.range());
                }
                at = found.start() + 1; // it begins with a letter of one byte
            }
        }
    }
}

/// Whether a value holds an address.
#[cfg(feature = "host")]
pub fn has_address(value: &str) -> bool {
    scheme(Side::Host, value, 0).is_some()
}

/// The text in the form values are compared in, with a space on both ends.
pub fn plain(side: Side, text: &str) -> String {
    let folded = folded(side, text);
    let mut words = String::with_capacity(folded.len() + 2);
    let mut write = |text: &str| {
        for word in text.split(|c| !is_letter(side, c)) {
            if !word.is_empty() {
                words.push(' ');
                words.push_str(word);
            }
        }
    };
    let mut from = 0;
    while let Some(found) = scheme(side, &folded, from) {
        write(&folded[from..found.start]);
        from = found.end;
    }
    write(&folded[from..]);
    if words.is_empty() {
        words.push(' ');
    }
    words.push(' ');
    words
}
