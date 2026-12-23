//! Letters of other scripts that a reader takes for Latin ones.
use std::{collections::BTreeMap, sync::LazyLock};

use crate::{FACTS, text::in_word};

/// The full stop of Chinese and Japanese, which a browser takes for a dot.
const FULL_STOP: char = '\u{3002}';

static ALIKE: LazyLock<BTreeMap<char, char>> = LazyLock::new(|| {
    let [these, latin] = const { FACTS.at("look_alikes").list() };
    these.chars().zip(latin.chars()).collect()
});

/// `text` with the letters that look Latin as Latin ones, in each word that has any. A word all of
/// another script is one of that script.
pub(crate) fn alike(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(c) = rest.chars().next() {
        let of_word = in_word(c);
        let end = rest.find(|c| in_word(c) != of_word).unwrap_or(rest.len());
        let (run, after) = rest.split_at(end);
        if of_word && run.contains(|c: char| c.is_ascii_alphabetic()) {
            out.extend(run.chars().map(|c| ALIKE.get(&c).copied().unwrap_or(c)));
        } else if run.chars().eq([FULL_STOP]) && !out.is_empty() && !after.is_empty() {
            out.push('.');
        } else {
            out.push_str(run);
        }
        rest = after;
    }
    out
}

/// Each of `forms`, and what `alike` makes of it where that is another.
pub(crate) fn with_alike(forms: &[String]) -> Vec<String> {
    let mut all = forms.to_vec();
    for form in forms {
        let other = alike(form);
        if !all.contains(&other) {
            all.push(other);
        }
    }
    all
}
