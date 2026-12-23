//! Leaves out of a settings file what is no one's to see: a value whose name says that it is a secret,
//! one that looks like a secret, and in Jarvis's own settings one whose key no setting has.

use std::borrow::Cow;

use jarvis_settings::{
    known::{is_known, unknown_values},
    words::strip,
};
use jarvis_system::names::folded;
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

use crate::told::TOLD;

const LONG_QUOTES: [&str; 2] = ["\"\"\"", "'''"];
const QUOTES: [char; 2] = ['"', '\''];

fn is_space(letter: char) -> bool {
    letter.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&letter)
}

/// Whether a letter can be part of a flag: `[\w-]` in Python.
fn in_flag(letter: char) -> bool {
    if letter.is_ascii() {
        return letter.is_ascii_alphanumeric() || matches!(letter, '_' | '-');
    }
    let group = letter.general_category_group();
    matches!(
        group,
        GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
    )
}

fn in_name(letter: char) -> bool {
    in_flag(letter) || letter == '.'
}

/// How much of the start of `text` is made of such letters.
fn run(text: &str, of: impl Fn(char) -> bool) -> usize {
    text.find(|letter| !of(letter)).unwrap_or(text.len())
}

/// The words of a name: `api_key`, `refresh-token` and `apiKey` have two each.
fn words(name: &str) -> Vec<&str> {
    let mut words = Vec::new();
    let (mut start, bytes) = (0, name.as_bytes());
    for (at, byte) in bytes.iter().enumerate() {
        let before = at.checked_sub(1).map(|at| bytes[at]);
        let after = bytes.get(at + 1);
        if matches!(byte, b'_' | b'.' | b'-') {
            words.push(&name[start..at]);
            start = at + 1;
        } else if byte.is_ascii_uppercase()
            && before.is_some_and(|before| {
                before.is_ascii_lowercase()
                    || (before.is_ascii_uppercase() && after.is_some_and(u8::is_ascii_lowercase))
            })
        {
            words.push(&name[start..at]);
            start = at;
        }
    }
    words.push(&name[start..]);
    words
}

/// Whether the name of a setting says that it holds a secret.
fn is_secret(name: &str) -> bool {
    let names = &TOLD.secret_names;
    words(name).into_iter().any(|word| {
        let word = folded(word);
        let joined = |ending: &String| {
            let beginning = word.strip_suffix(ending.as_str());
            beginning.is_some_and(|start| names.beginnings.iter().any(|one| one == start))
        };
        names.words.contains(&word) || names.endings.iter().any(joined)
    })
}

/// What a value leaves open at the end of a line, so that it goes on in the next.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
struct Open {
    /// The quotes that close a long text.
    long: Option<&'static str>,
    /// How many brackets are not closed yet.
    depth: usize,
    /// The line ended in a backslash.
    joined: bool,
}

impl Open {
    fn is_open(self) -> bool {
        self != Self::default()
    }

    /// Whether a value goes on because the line ends in a backslash.
    fn after(line: &str) -> Self {
        Self {
            joined: line.trim_end_matches(is_space).ends_with('\\'),
            ..Self::default()
        }
    }
}

/// Where the text in quotes that starts at `at` ends: at the end of the line when nothing closes it.
fn quote_end(text: &str, at: usize) -> usize {
    let bytes = text.as_bytes();
    let (quote, mut end) = (bytes[at], at + 1);
    while end < bytes.len() {
        match bytes[end] {
            b'\\' if quote == b'"' => end += 2,
            byte if byte == quote => return end + 1,
            _ => end += 1,
        }
    }
    bytes.len()
}

/// Where the value that starts at `at` ends, and what it leaves open.
///
/// It is a text in quotes, a long one, a list or table over as many lines as it takes, or plain: up to a
/// space, comma or closing bracket, or with `to_end` to the end of the line. With `held` it goes on from
/// the line before, and `at` is 0.
fn value_end(text: &str, at: usize, held: Open, to_end: bool) -> (usize, Open) {
    if held.joined {
        return (text.len(), Open::after(text));
    }
    let (mut end, mut long, mut depth) = (at, held.long, held.depth);
    if !held.is_open() {
        let value = &text[at..];
        long = LONG_QUOTES
            .into_iter()
            .find(|quotes| value.starts_with(quotes));
        if let Some(quotes) = long {
            end += quotes.len();
        } else if value.starts_with(QUOTES) {
            return (quote_end(text, at), Open::default());
        } else if !value.starts_with(['{', '[']) {
            let ends = |letter| is_space(letter) || ",}]\"'".contains(letter);
            let end = if to_end {
                text.len()
            } else {
                at + run(value, |letter| !ends(letter))
            };
            let goes_on = end == text.len();
            return (
                end,
                if goes_on {
                    Open::after(text)
                } else {
                    Open::default()
                },
            );
        }
    }
    if let Some(quotes) = long {
        return match text[end..].find(quotes) {
            Some(close) => (end + close + quotes.len(), Open::default()),
            None => (
                text.len(),
                Open {
                    long,
                    ..Open::default()
                },
            ),
        };
    }
    let bytes = text.as_bytes();
    while end < bytes.len() {
        match bytes[end] {
            b'"' | b'\'' => {
                end = quote_end(text, end);
                continue;
            }
            b'{' | b'[' => depth += 1,
            b'}' | b']' => {
                depth = depth.saturating_sub(1);
                if depth == 0 {
                    return (end + 1, Open::default());
                }
            }
            _ => {}
        }
        end += 1;
    }
    (
        end,
        Open {
            depth,
            ..Open::default()
        },
    )
}

/// A name in a line with what stands between it and its value.
struct Item<'a> {
    start: usize,
    name: &'a str,
    is_flag: bool,
    /// Where the value begins.
    end: usize,
}

/// The next `name = value`, `"name": value` or `--flag value` from `from` on.
fn next_item(line: &str, from: usize) -> Option<Item<'_>> {
    let bare = |at: usize| at + usize::from(line[at..].starts_with(QUOTES));
    let blank = |at: usize| at + run(&line[at..], is_space);
    let mut at = from;
    while at < line.len() {
        let end = at + run(&line[at..], in_name);
        if end == at {
            at += run(&line[at..], |letter| !in_name(letter));
            continue;
        }
        let sign = blank(bare(end));
        if line[sign..].starts_with(['=', ':']) {
            return Some(Item {
                start: at,
                name: &line[at..end],
                is_flag: false,
                end: blank(sign + 1),
            });
        }
        // A flag begins where no letter of one stands before it: at the start of the run or after a dot.
        let before = line[..at].chars().next_back();
        let first = !before.is_some_and(in_flag);
        let mut start = if first {
            at
        } else {
            at + run(&line[at..end], in_flag)
        };
        while start < end {
            let stop = start + run(&line[start..end], in_flag);
            let name = &line[start..stop];
            let value = bare(stop);
            let value = value + usize::from(line[value..].starts_with(','));
            let begins = blank(value);
            if name.len() > 2 && name.starts_with("--") && begins > value {
                return Some(Item {
                    start,
                    name,
                    is_flag: true,
                    end: begins,
                });
            }
            start = stop + 1; // after the dot
        }
        at = end;
    }
    None
}

/// Whether a line ends with the flag of a secret, whose value is then the next line.
fn ends_in_flag(line: &str) -> bool {
    let line = line.trim_end_matches(|letter| is_space(letter) || matches!(letter, ',' | '\\'));
    let line = line.strip_suffix(QUOTES).unwrap_or(line);
    let start = line.rfind(|letter| !in_flag(letter));
    let start = start.map_or(0, |at| {
        at + line[at..].chars().next().map_or(0, char::len_utf8)
    });
    let flag = &line[start..];
    flag.len() > 2 && flag.starts_with("--") && is_secret(flag)
}

/// The line with the value of every secret left out, and what is open at its end.
fn hide_line(line: &str) -> (String, Open) {
    let mut kept = String::new();
    let (mut at, mut from) = (0, 0);
    while let Some(item) = next_item(line, from) {
        from = item.end;
        let value = &line[item.end..];
        if item.start < at || value.is_empty() || !is_secret(item.name) {
            continue;
        }
        if item.is_flag && (value.starts_with("--") || strip(value) == "\\") {
            continue; // it has no value on this line
        }
        // A value whose name starts the line may hold spaces.
        let blank = |letter| matches!(letter, '"' | '\'' | ' ' | '\t');
        let to_end = !item.is_flag && line[..item.start].chars().all(blank);
        let (end, held) = value_end(line, item.end, Open::default(), to_end);
        kept += &line[at..item.end];
        kept += &TOLD.hidden;
        at = end;
        if held.is_open() {
            return (kept, held);
        }
    }
    kept += &line[at..];
    (kept, Open::default())
}

/// The text without the values that are secrets by their name or their look.
pub fn secrets(text: &str) -> String {
    let mut lines: Vec<String> = Vec::new();
    let mut held = Open::default();
    let mut after_flag = false;
    for line in text.split('\n') {
        let mut rest = line;
        if held.is_open() {
            let end;
            (end, held) = value_end(line, 0, held, true);
            rest = &line[end..];
            if strip(rest).is_empty() {
                continue;
            }
        }
        let shown = if after_flag && !strip(rest).is_empty() {
            format!("{}{}", &rest[..run(rest, is_space)], TOLD.hidden)
        } else {
            let shown;
            (shown, held) = hide_line(rest);
            shown
        };
        after_flag = !held.is_open() && ends_in_flag(line);
        lines.push(shown);
    }
    // What stands in the place of a value is not taken for one.
    let hidden = lines.join("\n");
    let parts = hidden.split(&TOLD.hidden).map(jarvis_secrets::masked);
    parts.collect::<Vec<_>>().join(&TOLD.hidden)
}

/// Jarvis's settings without the values of keys that no setting has: one that is misspelt may hold what
/// its right name would have hidden.
pub fn unknown(text: &str) -> Cow<'_, str> {
    let Some(values) = unknown_values(text) else {
        return Cow::Owned(unknown_in_lines(text));
    };
    let mut shown = String::new();
    let mut at = 0;
    for value in values {
        shown += &text[at..value.start];
        shown += &TOLD.hidden;
        at = value.end;
    }
    shown += &text[at..];
    Cow::Owned(shown)
}

/// The same for a file that is broken, line by line: only what is surely known stays.
fn unknown_in_lines(text: &str) -> String {
    let parts = |way: &str| -> Vec<String> {
        let parts = way.split('.');
        parts
            .map(|part| strip(part).trim_matches(QUOTES).to_owned())
            .collect()
    };
    let mut section: Vec<String> = Vec::new();
    let mut lines = Vec::new();
    // What is open, and whether it is shown.
    let (mut held, mut is_shown) = (Open::default(), true);
    for line in text.split('\n') {
        if held.is_open() {
            let end;
            (end, held) = value_end(line, 0, held, true);
            let rest = strip(&line[end..]);
            if is_shown && !line.contains('{') && (rest.is_empty() || rest.starts_with('#')) {
                lines.push(line.to_owned());
            }
            continue;
        }
        let bare = strip(line);
        if bare.is_empty() || bare.starts_with('#') {
            lines.push(line.to_owned());
        } else if let Some(name) = bare
            .strip_prefix('[')
            .and_then(|name| name.strip_suffix(']'))
            && let name = name.trim_matches(['[', ']'])
            && name.chars().all(in_name)
        {
            section = parts(name);
            lines.push(line.to_owned());
        } else if let Some((key, value)) = line.split_once('=') {
            let way: Vec<_> = section.iter().cloned().chain(parts(key)).collect();
            is_shown = is_known(&way) && !value.contains('{');
            let begins = key.len() + 1 + run(value, is_space);
            held = value_end(line, begins, Open::default(), true).1;
            lines.push(match is_shown {
                true => line.to_owned(),
                false => format!("{key}= {}", TOLD.hidden),
            });
        } else {
            lines.push(TOLD.hidden.clone());
        }
    }
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_name_says_what_is_secret() {
        for name in [
            "api_key",
            "apiKey",
            "APIKey",
            "refresh-token",
            "secretkey",
            "accesstoken",
            "--api-key",
            "client.secret",
            "\u{212a}EY",
            "PASSWORD",
        ] {
            assert!(is_secret(name), "{name}");
        }
        for name in [
            "max_tokens",
            "keyboard",
            "monkey",
            "author",
            "turkey",
            "tokenizer",
            "key1",
        ] {
            assert!(!is_secret(name), "{name}");
        }
    }

    #[test]
    fn a_misspelt_or_new_key_keeps_its_value() {
        let text = "[audio]\nvoice = \"af_heart\"\nvoize = \"one\"\n\n[spotfy]\nid = \"two\"\n\
                    [boundaries.classes]\nwrite_file = \"deny\"\n[shell]\nenabled = { deep = \"three\" }\n";
        let shown = unknown(text);
        for gone in ["one", "two", "three"] {
            assert!(!shown.contains(gone), "{shown}");
        }
        for kept in [
            "af_heart",
            "voize = (hidden)",
            "id = (hidden)",
            "write_file = \"deny\"",
        ] {
            assert!(shown.contains(kept), "{shown}");
        }
    }

    #[test]
    fn a_broken_file_shows_only_what_is_surely_known() {
        let text = "[audio]\nvoice = \"af_heart\"\napi_kye = \"one\ntwo\"\nvoize = '''\nthree\n'''\n\
                    wake_words = [\n  \"hey_jarvis\",\n]\nlist = [\n  \"four\",\n]\n= five\n\
                    wake_thresholds = { x = \"six\" }\n";
        let shown = unknown(text);
        for gone in ["one", "two", "three", "four", "five", "six"] {
            assert!(!shown.contains(gone), "{shown}");
        }
        for kept in ["[audio]", "voice = \"af_heart\"", "\"hey_jarvis\","] {
            assert!(shown.contains(kept), "{shown}");
        }
    }

    #[test]
    fn a_secret_is_known_by_its_look_too() {
        let token = format!("ghp_{}", "a1B2c3D4e5".repeat(4));
        let shown = secrets(&format!("args = [\"{token}\"]"));
        assert!(!shown.contains(&token), "{shown}");
        assert!(!secrets("url = \"https://me:hunter22@host.example/x\"").contains("hunter22"));
    }

    #[test]
    fn a_very_long_line_takes_no_time() {
        let line = "a".repeat(256 * 1024) + "--".repeat(1000).as_str();
        assert_eq!(hide_line(&line).0, line);
        assert_eq!(hide_line(&"a.--b".repeat(50_000)).1, Open::default());
    }
}
