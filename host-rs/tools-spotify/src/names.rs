//! Names from Spotify and names as they were heard: how alike they are, and how they are said.
//!
//! Every rule gives what Python gives (`jarvis_host/spotify/ops.py`), down to the last bit of a
//! likeness, because which song plays hangs on it.

use std::sync::LazyLock;

use caseless::default_case_fold_str;
use jarvis_tools_web::{
    alike::ratio,
    text::{is_printable, is_space, one_line},
};
use regex::Regex;
use serde_json::{Map, Value};
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory as _};

use crate::facts::{FACTS, say};

pub type Item = Map<String, Value>;

/// A value as a JSON object, or an empty one.
pub fn obj(value: Option<&Value>) -> Item {
    value
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default()
}

/// The objects in a list. Spotify may put `null` between them.
pub fn objs(value: Option<&Value>) -> Vec<Item> {
    let list = value
        .and_then(Value::as_array)
        .map_or(&[][..], Vec::as_slice);
    list.iter().filter_map(Value::as_object).cloned().collect()
}

/// A field's text, "" for anything else.
pub fn text<'a>(item: &'a Item, key: &str) -> &'a str {
    item.get(key).and_then(Value::as_str).unwrap_or_default()
}

pub fn folded(text: &str) -> String {
    default_case_fold_str(text)
}

/// Lower case, letters and digits alone.
pub fn letters(text: &str) -> String {
    let kept = |c: &char| {
        matches!(
            c.general_category_group(),
            GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
        )
    };
    folded(text).chars().filter(kept).collect()
}

/// How alike two names are by spelling, without case, spaces and punctuation.
pub fn similarity(heard: &str, name: &str) -> f64 {
    ratio(&letters(heard), &letters(name))
}

/// A name as one short line. Names are other people's text: a long or many-lined title must not
/// turn a question into something else.
pub fn spoken(name: &str) -> String {
    let shown: String = name
        .chars()
        .map(|c| if is_printable(c) { c } else { ' ' })
        .collect();
    let line = one_line(&shown);
    let most = FACTS.limits.spoken_name;
    if line.chars().count() <= most {
        return line;
    }
    let cut: String = line.chars().take(most - 1).collect();
    format!("{}…", cut.trim_end_matches(is_space))
}

/// A track or album with its artists: "Low Tide by Glass Harbor, Paper Moons".
pub fn with_artists(item: &Item) -> String {
    let artists: Vec<String> = objs(item.get("artists"))
        .iter()
        .filter_map(|artist| Some(said(artist.get("name")?)).filter(|name| !name.is_empty()))
        .collect();
    let name = item.get("name").map_or("something".into(), said);
    if artists.is_empty() {
        name
    } else {
        format!("{name} by {}", artists.join(", "))
    }
}

/// `str(value)` for a name, which is text or, from a careless server, null.
fn said(value: &Value) -> String {
    match value {
        Value::String(text) => text.clone(),
        Value::Null => "None".into(),
        other => other.to_string(),
    }
}

/// A bracketed part that only says which version of a song this is. As in Python, a space is also one
/// of the four separators of old data files, a word is made of letters, numbers and `_` alone, and an
/// i may have its dot or not. That a letter is one is asked without folding its case, which would
/// make a letter of a mark (U+0345).
static VERSION: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)[\s\x1c-\x1f]*[(\[][\s\x1c-\x1f]*",
        r"(?:(?:l[iıİ]ve|remaster|featur[iıİ]ng)[^)\]]*",
        r"|(?:\d{4}|feat|ft)(?:(?-i:[^)\]\p{L}\p{N}_])[^)\]]*)?)[)\]]",
    ))
    .expect("a fixed pattern")
});
static FEATURING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"(?i)[\s\x1c-\x1f]+(?:feat|ft|featur[iıİ]ng)",
        r"(?:(?-i:[^\p{L}\p{N}_\n])[^\n]*)?\n?$",
    ))
    .expect("a fixed pattern")
});

/// A song's title without its version: no "(Live ...)", "- Remastered", "feat. ...".
pub fn base_title(name: &str) -> String {
    let bare = VERSION.replace_all(name, "");
    let bare = FEATURING.replace(&bare, "");
    let title = bare.split(" - ").next().unwrap_or_default();
    title.trim_matches(is_space).to_owned()
}

/// A song whatever its version: its base title with its first artist.
fn song_key(item: &Item) -> String {
    let artists = objs(item.get("artists"));
    let artist = artists.first().map_or(String::new(), |first| {
        match first.get("uri").map(said_or_empty) {
            Some(uri) if !uri.is_empty() => uri,
            _ => letters(&first.get("name").map_or(String::new(), said)),
        }
    });
    let name = item.get("name").map_or(String::new(), said);
    format!("{}|{artist}", letters(&base_title(&name)))
}

fn said_or_empty(value: &Value) -> String {
    match value {
        Value::Null | Value::Bool(false) => String::new(),
        other => said(other),
    }
}

/// What makes a track the same for the queue: its URI, and its song in any version.
pub fn identities(item: &Item) -> [String; 2] {
    let uri = item.get("uri").map_or(String::new(), said);
    [uri, format!("song:{}", song_key(item))]
}

/// The code of the recording a track holds, or "".
pub fn isrc(track: &Item) -> String {
    let ids = track.get("external_ids").and_then(Value::as_object);
    let code = ids.and_then(|ids| ids.get("isrc")).and_then(Value::as_str);
    code.map_or(String::new(), |code| {
        code.trim_matches(is_space).to_uppercase()
    })
}

/// Text fit for the value of a search filter.
pub fn unquoted(text: &str) -> String {
    one_line(&text.replace('"', " "))
}

/// The refusal that lists names alike enough to be what was said.
pub fn which(close: &[String]) -> String {
    let mut shown: Vec<String> = close
        .iter()
        .take(FACTS.limits.named)
        .map(|n| spoken(n))
        .collect();
    let last = shown.pop().unwrap_or_default();
    format!("that could be {} or {last}", shown.join(", "))
}

/// A length of time as it is said: "1 minute 35 seconds".
pub fn clock(seconds: u64) -> String {
    let said: Vec<String> = [(seconds / 60, "minute"), (seconds % 60, "second")]
        .into_iter()
        .filter(|(count, _)| *count > 0)
        .map(|(count, unit)| counted(count, unit))
        .collect();
    if said.is_empty() {
        "0 seconds".into()
    } else {
        said.join(" ")
    }
}

/// Milliseconds as seconds.
pub fn from_ms(length: u64) -> f64 {
    #[expect(
        clippy::cast_precision_loss,
        reason = "a song is far shorter than 2^52 ms"
    )]
    let length = length as f64;
    length / 1000.0
}

fn counted(count: u64, unit: &str) -> String {
    format!("{count} {unit}{}", if count == 1 { "" } else { "s" })
}

/// A wait, rounded up: "37 seconds", "5 minutes".
pub fn wait(seconds: f64) -> String {
    #[expect(
        clippy::cast_possible_truncation,
        clippy::cast_sign_loss,
        reason = "between zero and an hour"
    )]
    let whole = seconds.ceil().max(0.0) as u64;
    match whole {
        0..60 => counted(whole, "second"),
        60..3600 => counted(whole.div_ceil(60), "minute"),
        _ => counted(whole.div_ceil(3600), "hour"),
    }
}

/// One of a text's fixed steps.
pub fn step(name: &str) -> String {
    say("step", name, &[])
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use super::*;

    /// Python gives the same (`tests/test_spotify_cases.py`).
    #[test]
    fn names_are_read_as_python_reads_them() {
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/spotify_names.json"))
                .unwrap();
        for case in cases["alike"].as_array().unwrap() {
            let [heard, name, likeness] = case.as_array().unwrap().as_slice() else {
                panic!("three to a case");
            };
            let (heard, name) = (heard.as_str().unwrap(), name.as_str().unwrap());
            let found = similarity(heard, name);
            assert!(
                found.to_bits() == likeness.as_f64().unwrap().to_bits(),
                "{case}: {found}"
            );
        }
        type Rule = fn(&str) -> String;
        let rules: [(&str, Rule); 4] = [
            ("letters", letters),
            ("spoken", spoken),
            ("base_title", base_title),
            ("unquoted", unquoted),
        ];
        for (rule, says) in rules {
            for (given, wanted) in cases[rule].as_object().unwrap() {
                assert_eq!(says(given), wanted.as_str().unwrap(), "{rule} of {given:?}");
            }
        }
        for (seconds, wanted) in cases["wait"].as_object().unwrap() {
            assert_eq!(wait(seconds.parse().unwrap()), wanted.as_str().unwrap());
        }
        for (seconds, wanted) in cases["clock"].as_object().unwrap() {
            assert_eq!(clock(seconds.parse().unwrap()), wanted.as_str().unwrap());
        }
    }
}
