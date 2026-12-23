//! What the user's words name. The patterns look around a match, and read letters as Python does.

use std::sync::LazyLock;

use fancy_regex::{Regex, RegexBuilder, escape};

use crate::{listing::SPACE, path::Pure};

/// A pattern with the names of the kinds of characters filled in.
fn filled(text: &str) -> String {
    text.replace("{word}", r"\p{L}\p{N}_")
        .replace("{digit}", r"\p{Nd}")
        .replace("{space}", SPACE)
        .replace("{no_space}", r"[^\s\x1c-\x1f]")
}

pub fn pattern(text: &str) -> Regex {
    Regex::new(&filled(text)).expect("a pattern")
}

/// Whether a pattern with a name of the user's in it is in the text. One that cannot be looked for is not.
/// The patterns take a few steps for each character, so words of any length are read to their end.
fn has(pattern: &str, name: &str, text: &str) -> bool {
    let pattern = filled(pattern).replace("{name}", &escape(name));
    let found = RegexBuilder::new(&pattern)
        .backtrack_limit(usize::MAX)
        .build();
    found.is_ok_and(|found| found.is_match(text).unwrap_or(false))
}

static SINGLE: LazyLock<Regex> = LazyLock::new(|| pattern(r"(?<![{word}])'[^'\n]*'(?![{word}])"));
static DOUBLE: LazyLock<Regex> =
    LazyLock::new(|| pattern("“[^”]*”|\"[^\"]*\"|\u{2018}[^\u{2019}]*\u{2019}"));

/// The words without what they quote. Words that cannot be read so say nothing.
pub fn instruction_text(words: &str) -> String {
    let single = SINGLE.try_replacen(words, 0, " ").unwrap_or_default();
    let double = DOUBLE.try_replacen(&single, 0, " ");
    double.unwrap_or_default().into_owned()
}

/// Whether a folder is not one below the workspace.
pub fn is_elsewhere(project: &str) -> bool {
    project.starts_with('/') || Pure::new(project).has_dots()
}

/// Whether the words name this folder as a whole part of a path, never as a piece of another name.
pub fn names_folder(project: &str, texts: &[&str]) -> bool {
    if is_elsewhere(project) || project == "." {
        return false;
    }
    let folder = r"(?<![{word}./-])(?:\./|/workspace/)?{name}(?![{word}-]|\.[{word}])";
    texts.iter().any(|text| has(folder, project, text))
}

/// The same for a file, or a folder that it is in.
pub fn names_file(place: &str, texts: &[&str]) -> bool {
    let file = r"(?<![{word}./-])(?:\./|/workspace/)?{name}(?![{word}-]|/[{word}.]|\.[{word}])";
    texts.iter().any(|text| has(file, place, text))
}

/// Whether the words name the whole workspace, spelled as `target` is.
pub fn names_all(target: &str, texts: &[&str]) -> bool {
    let all = r"(?<!{no_space}){name}(?={space}|$|[,!?]|\.(?:{space}|$))";
    texts.iter().any(|text| has(all, target, text))
}
