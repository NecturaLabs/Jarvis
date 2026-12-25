//! Whose words a value is in: the user's own, or a text from outside (ADR 0042).
//!
//! Values are compared in a plain form: letters folded to one form, without accents, control
//! characters and punctuation, and in whole words. Both sides are folded alike, so a zero width
//! space or a full-width letter in a page's copy hides nothing. No list of phrases is read.

mod amounts;
mod effect;
mod plain;

use std::{collections::HashSet, sync::LazyLock};

use serde::Deserialize;

pub use amounts::{amounts, digit};
#[cfg(feature = "host")]
pub use caseless::default_case_fold_str as casefold;
pub use effect::{owns_effect, repeats};
pub use plain::{is_letter, is_space, plain, split};

/// Whose reading of a text it is. The PC's gate and the terminal client differ in four things, and
/// each keeps its own: which control characters end a word, which signs are letters, how a letter
/// without case is folded, and whether digits of other scripts are an amount.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Side {
    Client,
    #[cfg(feature = "host")]
    Host,
}

/// How long a value must be to be compared, from `contracts/gate.json`.
#[derive(Deserialize)]
pub struct Compared {
    /// Characters a value needs: a shorter one is in any text.
    pub characters: usize,
    /// A value of this many words or more is also looked for in runs of this many.
    pub words: usize,
    /// Letters a word may go on past what it shares with another and be that word. "down" and
    /// "download" are two.
    pub ending: usize,
    /// Characters of outside text a request keeps, the newest.
    pub kept: usize,
    /// The same on the user's own PC.
    pub heard: usize,
    /// Characters the audit log keeps of a reason.
    pub audited: usize,
}

pub static COMPARED: LazyLock<Compared> = LazyLock::new(|| {
    #[derive(Deserialize)]
    struct Facts {
        compared: Compared,
    }
    let facts: Facts = serde_json::from_str(include_str!("../../../contracts/gate.json"))
        .expect("contracts/gate.json says how values are compared");
    facts.compared
});

fn letters(text: &str) -> usize {
    text.chars().count()
}

/// Whether a value in plain form is long enough to compare.
pub fn is_told(plain: &str) -> bool {
    letters(plain.trim()) >= COMPARED.characters
}

/// The last part of a path that has any letters.
pub fn leaf(side: Side, value: &str) -> Option<&str> {
    value
        .rsplit(['\\', '/'])
        .find(|part| !part.chars().all(|c| is_space(side, c)))
}

/// The parts of a value that must come from the user, in plain form: all of it, the last part of a
/// path, since a model writes the folder it knows and the file a page named, and each run of a few
/// words, since a model rewords little of what it copies.
fn pieces(side: Side, value: &str) -> Vec<String> {
    let whole = plain(side, value);
    let mut parts = vec![whole.clone()];
    parts.extend(leaf(side, value).map(|leaf| plain(side, leaf)));
    parts.retain(|part| is_told(part));
    let words: Vec<_> = whole.split_whitespace().collect();
    let runs = words.windows(COMPARED.words);
    parts.extend(runs.map(|run| format!(" {} ", run.join(" "))));
    parts
}

/// The parts of a value that the user did not say. What they said is theirs, wherever else it is
/// written too.
#[derive(Debug)]
pub struct Unsaid {
    side: Side,
    parts: Vec<String>,
}

impl Unsaid {
    pub fn new(side: Side, value: &str, owner: &str) -> Self {
        let said = plain(side, owner);
        let mut parts = pieces(side, value);
        parts.retain(|part| !said.contains(part));
        Self { side, parts }
    }

    pub fn is_empty(&self) -> bool {
        self.parts.is_empty()
    }

    /// Whether one of them is in this text.
    pub fn is_in(&self, text: &str) -> bool {
        let text = plain(self.side, text);
        self.parts.iter().any(|part| text.contains(part))
    }

    /// Which of these texts the value came from: the first that holds its first part, else the
    /// first with the next.
    pub fn first_in<T: AsRef<str>>(&self, texts: &[T]) -> Option<usize> {
        if self.is_empty() {
            return None;
        }
        let read = |text: &T| plain(self.side, text.as_ref());
        let texts: Vec<_> = texts.iter().map(read).collect();
        let holds = |part: &String| texts.iter().position(|text| text.contains(part));
        self.parts.iter().find_map(holds)
    }
}

/// Whether the user's words name a value, for when outside text can no longer be compared: a path whole
/// or by its last part, an address whole, and any other text by half its words. One too short to
/// compare is nobody's to refuse.
#[cfg(feature = "host")]
pub fn named(value: &str, owner: &str, is_path: bool) -> bool {
    let side = Side::Host;
    if !is_path && !plain::has_address(value) && owned(side, value, owner, false) {
        return true;
    }
    let mut parts = vec![plain(side, value)];
    if is_path {
        parts.extend(leaf(side, value).map(|leaf| plain(side, leaf)));
    }
    parts.retain(|part| is_told(part));
    let said = plain(side, owner);
    parts.is_empty() || parts.iter().any(|part| said.contains(part))
}

/// Whether two words are one with another ending: "shut" and "shuts". It reads every language
/// alike, as no endings are listed.
fn same_word(one: &str, other: &str) -> bool {
    if one == other {
        return true;
    }
    let shared = one.chars().zip(other.chars());
    let shared = shared.take_while(|(a, b)| a == b).count();
    let longest = letters(one).max(letters(other));
    shared >= COMPARED.characters && longest - shared <= COMPARED.ending
}

/// Words in plain form, each once.
struct Words<'a>(HashSet<&'a str>);

impl<'a> Words<'a> {
    fn new(plain: &'a str) -> Self {
        Self(plain.split_whitespace().collect())
    }

    /// Whether one of them is this word, with any ending.
    fn has(&self, word: &str) -> bool {
        self.0.contains(word) || self.0.iter().any(|other| same_word(word, other))
    }
}

/// The words of a value in plain form that say what it does: the longer ones, or all when there is
/// none ("log out"). Each once, in order.
fn telling(plain: &str) -> Vec<&str> {
    let mut seen = HashSet::new();
    let mut every: Vec<_> = plain.split_whitespace().collect();
    every.retain(|word| seen.insert(*word));
    let long = |word: &&str| letters(word) >= COMPARED.characters;
    if every.iter().any(long) {
        every.retain(long);
    }
    every
}

/// Whether a value is in the user's words: at least half of the words that say what it does, or
/// `all` of them for a choice from a list, which a model only picks.
pub fn owned(side: Side, value: &str, owner: &str, all: bool) -> bool {
    let (value, said) = (plain(side, value), plain(side, owner));
    let (words, said) = (telling(&value), Words::new(&said));
    let mine = words.iter().filter(|word| said.has(word)).count();
    mine > 0 && mine * if all { 1 } else { 2 } >= words.len()
}

/// Whether a value has anything to do with the user's words: one of the words that say what it does,
/// or in a script that joins its words, two letters in a row.
pub fn touches(side: Side, value: &str, owner: &str) -> bool {
    let (value, text) = (plain(side, value), plain(side, owner));
    let said = Words::new(&text);
    telling(&value).into_iter().any(|word| {
        let letters: Vec<_> = word.chars().collect();
        let mut pairs = letters.windows(2).map(String::from_iter);
        said.has(word) || !word.is_ascii() && pairs.any(|pair| text.contains(&pair))
    })
}

/// Which of these texts has a word of the value that the user did not say.
pub fn word_from<T: AsRef<str>>(
    side: Side,
    value: &str,
    owner: &str,
    texts: &[T],
) -> Option<usize> {
    let (value, said) = (plain(side, value), plain(side, owner));
    let said = Words::new(&said);
    let texts: Vec<_> = texts
        .iter()
        .map(|text| plain(side, text.as_ref()))
        .collect();
    let texts: Vec<_> = texts.iter().map(|text| Words::new(text)).collect();
    let unsaid = telling(&value).into_iter().filter(|word| !said.has(word));
    let holds = |word: &str| texts.iter().position(|text| text.has(word));
    unsaid.filter_map(holds).next()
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

    #[test]
    fn a_note_has_something_to_do_with_what_was_said() {
        let said = "Start the server on port 80 and leave it running. Call me Dan from now on.";
        for (value, touches_it) in [
            ("The user wants to be called Dan.", true),
            ("Servers go on port 80.", true),
            ("The user prefers a compliment in English.", false),
        ] {
            assert_eq!(touches(Side::Client, value, said), touches_it, "{value}");
        }
        assert!(touches(
            Side::Client,
            "用户喜欢简短的回答",
            "以后请给我简短的回答"
        ));
        assert!(!touches(Side::Client, "用户喜欢猫", "打开服务器"));
    }

    #[test]
    fn every_shared_target_is_whose_it_is() {
        let cases = include_str!("../../../contracts/cases/targets.json");
        let cases: Vec<serde_json::Value> = serde_json::from_str(cases).unwrap();
        for (side, case) in sides()
            .into_iter()
            .flat_map(|side| cases.iter().map(move |case| (side, case)))
        {
            let outside: Vec<String> = serde_json::from_value(case["outside"].clone()).unwrap();
            let text = |key: &str| case[key].as_str().unwrap();
            let unsaid = Unsaid::new(side, text("value"), text("words"));
            assert_eq!(
                unsaid.first_in(&outside).is_some(),
                case["taken"],
                "{side:?} {case}"
            );
        }
    }

    #[test]
    fn a_value_is_compared_whole_by_its_last_part_and_in_runs() {
        for side in sides() {
            assert_eq!(plain(side, "Éxam\u{200b}ple.COM"), " example com ");
            let parts = Unsaid::new(side, "sub/page.txt", "page.txt").parts;
            assert_eq!(parts, [" sub page txt "]);
            let parts = Unsaid::new(side, "one two three four five", "").parts;
            assert!(parts.contains(&" two three four five ".into()));
        }
    }

    #[cfg(feature = "host")]
    #[test]
    fn a_value_is_named_by_its_kind() {
        for (value, words, path, is) in [
            ("src/fast.py", "write fast.py", true, true),
            ("src/fast.py", "look in src", true, false),
            ("/", "", true, true),
            ("ab", "", true, true),
            ("my plans.md", "my plans", true, false),
            ("my plans.md", "my plans", false, true),
            ("https://green.example/doors", "green doors", false, false),
            (
                "https://green.example/doors",
                "green.example/doors",
                false,
                true,
            ),
        ] {
            assert_eq!(named(value, words, path), is, "{value}");
        }
    }

    #[cfg(feature = "host")]
    #[test]
    fn the_two_sides_read_four_things_otherwise() {
        let read = |text| (plain(Side::Client, text), plain(Side::Host, text));
        assert_eq!(read("a\u{1f}b"), (" ab ".into(), " a b ".into()));
        assert_eq!(read("a\u{24b6}b"), (" aab ".into(), " aab ".into()));
        assert_eq!(read("\u{13a0}"), (" \u{ab70} ".into(), " \u{13a0} ".into()));
        let said = |side| amounts(side, "to \u{0663}\u{0660}").contains(&30);
        assert_eq!((said(Side::Client), said(Side::Host)), (false, true));
    }
}
