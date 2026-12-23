//! What a program is called: by its files, on the screen and by who asks for it.

use jarvis_tools_desktop::text::{folded, strip};
use jarvis_tools_web::text::is_printable;
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

use crate::facts::FACTS;

/// What stands for a byte that is no text. Like Python's stand-in it is in no word and is never
/// shown.
const NO_TEXT: char = '\u{ffff}';

/// The words of a command line. A byte that is no text stays one character, so that two different
/// names never become the same by being mended.
pub fn from_bytes(bytes: &[u8]) -> String {
    let mut text = String::with_capacity(bytes.len());
    for part in bytes.utf8_chunks() {
        text.push_str(part.valid());
        text.extend(part.invalid().iter().map(|_| NO_TEXT));
    }
    text
}

/// The last part of a path. A Windows one, as a Wine game's, has other separators and a drive.
pub fn last_part(path: &str) -> &str {
    if !path.contains('\\') {
        return file_name(path);
    }
    let ends = ['/', '\\'];
    if let Some(shared) = path
        .strip_prefix(ends)
        .and_then(|path| path.strip_prefix(ends))
    {
        // `\\server\share\…`: the first two parts name the place.
        let below = shared.splitn(3, ends).nth(2);
        return below.map_or("", |below| last(below, &ends));
    }
    let mut start = path.chars();
    let drive = start.next().is_some() && start.next() == Some(':');
    last(if drive { start.as_str() } else { path }, &ends)
}

pub fn file_name(path: &str) -> &str {
    last(path, &['/'])
}

fn last<'a>(path: &'a str, ends: &[char]) -> &'a str {
    let named = |part: &&str| !part.is_empty() && *part != ".";
    path.rsplit(ends).find(named).unwrap_or_default()
}

/// The words of a text, in small letters: runs of letters and digits.
fn words(text: &str) -> Vec<String> {
    let in_word = |c: char| {
        matches!(
            c.general_category_group(),
            GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
        )
    };
    folded(text)
        .split(|c| !in_word(c))
        .filter(|word| !word.is_empty())
        .map(ToOwned::to_owned)
        .collect()
}

/// A name as somebody says it, without the words that name no program: "the", "app", "game".
pub fn spoken(name: &str) -> Vec<String> {
    let mut words = words(name);
    words.retain(|word| !FACTS.filler.contains(word));
    words
}

/// Whether `name` is the one that was `spoken`: its words in a row, or the same letters.
pub fn is_named(spoken: &[String], name: &str) -> bool {
    let mut words = words(name);
    if words.len() > 1 && words.last().is_some_and(|word| word == "exe") {
        words.pop();
    }
    !words.is_empty()
        && (words.concat() == spoken.concat()
            || words
                .windows(spoken.len().max(1))
                .any(|part| part == spoken))
}

/// The start of what can be shown of another program's text.
pub fn printable(text: &str, limit: usize) -> String {
    let shown: String = text.chars().filter(|c| is_printable(*c)).collect();
    strip(&shown).chars().take(limit).collect()
}
