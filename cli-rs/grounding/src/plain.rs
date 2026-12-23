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

/// What a character counts as where values are compared: its look-alike form in small letters, without
/// marks and controls. This is what the whole text becomes, character by character: only marks change
/// places in the look-alike form, and they are left out.
fn push(side: Side, c: char, to: &mut String) {
    for c in std::iter::once(c).nfkd() {
        let mut bytes = [0; 4];
        if is_space(side, c) {
            to.push(' ');
        } else if !DROPPED.is_match(c.encode_utf8(&mut bytes)) {
            match side {
                Side::Client => c.to_lowercase().for_each(|c| match c {
                    'ß' => to.push_str("ss"),
                    'ς' => to.push('σ'),
                    c => to.push(c),
                }),
                #[cfg(feature = "host")]
                Side::Host => {
                    use caseless::Caseless as _;
                    to.extend(std::iter::once(c).default_case_fold());
                }
            }
        }
    }
}

/// How many characters are remembered, a power of two. A script has a few dozen letters.
const SEEN: usize = 256;

/// The last characters outside ASCII that were looked up, as a text has the same few again and again.
struct Seen<T>(Box<[Option<(char, T)>; SEEN]>);

impl<T: Copy> Seen<T> {
    fn new() -> Self {
        Self(Box::new([None; SEEN]))
    }

    fn get(&mut self, c: char, look: impl FnOnce() -> T) -> T {
        let place = &mut self.0[u32::from(c) as usize % SEEN];
        match place {
            Some((seen, found)) if *seen == c => *found,
            _ => place.insert((c, look())).1,
        }
    }
}

/// The text with look-alike forms made one, in small letters, and without marks and controls.
fn folded(side: Side, text: &str) -> String {
    let mut kept = String::with_capacity(text.len());
    let mut seen = Seen::new();
    // Where the forms of the characters outside ASCII are, one after another.
    let mut forms = String::new();
    for run in text.split_inclusive(|c: char| !c.is_ascii()) {
        let last = run.chars().next_back().filter(|c| !c.is_ascii());
        let ascii = &run[..run.len() - last.map_or(0, char::len_utf8)];
        for byte in ascii.bytes() {
            if is_space(side, byte.into()) {
                kept.push(' ');
            } else if !byte.is_ascii_control() {
                kept.push(byte.to_ascii_lowercase().into());
            }
        }
        let Some(c) = last else { continue };
        let (from, to) = seen.get(c, || {
            let from = forms.len();
            push(side, c, &mut forms);
            (from, forms.len())
        });
        kept.push_str(&forms[from..to]);
    }
    kept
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
    let mut seen = Seen::new();
    let mut ends = |c: char| match c.is_ascii() {
        true => !c.is_ascii_alphanumeric(),
        false => !seen.get(c, || is_letter(side, c)),
    };
    let mut write = |text: &str| {
        for word in text.split(&mut ends) {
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

#[cfg(test)]
mod tests {
    use super::*;

    fn sides() -> Vec<Side> {
        vec![
            Side::Client,
            #[cfg(feature = "host")]
            Side::Host,
        ]
    }

    /// The same without a shortcut, on the whole text at once.
    fn slowly(side: Side, text: &str) -> String {
        let read = text.nfkd().map(|c| if is_space(side, c) { ' ' } else { c });
        let read: String = read.collect();
        let read = DROPPED.replace_all(&read, "");
        match side {
            Side::Client => read.to_lowercase().replace('ß', "ss").replace('ς', "σ"),
            #[cfg(feature = "host")]
            Side::Host => caseless::default_case_fold_str(&read),
        }
    }

    #[test]
    fn every_character_is_read_as_in_a_whole_text() {
        let every: Vec<char> = ('\0'..=char::MAX).collect();
        for (side, some) in sides()
            .into_iter()
            .flat_map(|side| every.chunks(1000).map(move |some| (side, some)))
        {
            let text: String = some.iter().flat_map(|c| ['Σ', *c, 'a']).collect();
            assert_eq!(
                folded(side, &text),
                slowly(side, &text),
                "{side:?} {some:?}"
            );
        }
    }

    /// Characters of many scripts, some of which share a place among those that are remembered, with
    /// marks that change places, and ligatures that become several letters.
    #[test]
    fn a_text_of_any_characters_is_read_as_a_whole() {
        const BLOCKS: [(u32, u32); 12] = [
            (0x00, 0x7f),
            (0x00, 0x7f),
            (0xa0, 0x24f),
            (0x300, 0x3ff),
            (0x400, 0x4ff),
            (0x591, 0x6ff),
            (0xe00, 0xeff),
            (0x1e00, 0x1fff),
            (0x3040, 0x30ff),
            (0x4e00, 0x5200),
            (0xac00, 0xae00),
            (0xf900, 0xffef),
        ];
        let mut state = 0x2026_u64;
        let mut next = |below: usize| {
            state = state.wrapping_mul(0x5851_f42d_4c95_7f2d).wrapping_add(1);
            usize::try_from(state >> 33).unwrap() % below
        };
        for round in 0..20_000 {
            let few = 1 + next(BLOCKS.len());
            let text: String = (0..next(60))
                .filter_map(|_| {
                    let (from, to) = BLOCKS[next(few)];
                    char::from_u32(from + u32::try_from(next((to - from + 1) as usize)).unwrap())
                })
                .collect();
            for side in sides() {
                assert_eq!(
                    folded(side, &text),
                    slowly(side, &text),
                    "{round} {side:?} {text:?}"
                );
            }
        }
    }
}
