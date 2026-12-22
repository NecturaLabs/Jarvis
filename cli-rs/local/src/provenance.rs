use crate::Local;
use regex::Regex;
use serde_json::Value;
use std::sync::LazyLock;
use unicode_normalization::UnicodeNormalization;

static DROPPED: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\p{M}\p{Cf}\p{Cc}]").unwrap());
static SCHEME: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b(?:https?|ftp)://(?:www\.)?|\bwww\.").unwrap());

fn plain(s: &str) -> String {
    let folded: String = s
        .nfkd()
        .map(|c| if c.is_whitespace() { ' ' } else { c })
        .collect();
    let folded = DROPPED
        .replace_all(&folded, "")
        .to_lowercase()
        .replace('ß', "ss")
        .replace('ς', "σ");
    let words = SCHEME
        .replace_all(&folded, " ")
        .split(|c: char| !c.is_alphanumeric())
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    format!(" {words} ")
}

fn pieces(target: &str, owner: &str) -> Vec<String> {
    let whole = plain(target);
    let mut parts = vec![whole.clone()];
    if let Some(leaf) = target.rsplit(['\\', '/']).find(|s| !s.trim().is_empty()) {
        parts.push(plain(leaf));
    }
    let words: Vec<_> = whole.split_whitespace().collect();
    parts.extend(words.windows(4).map(|w| format!(" {} ", w.join(" "))));
    let said = plain(owner);
    parts.retain(|part| part.trim().chars().count() >= 4 && !said.contains(part));
    parts
}

pub(crate) struct Evidence {
    origin: &'static str,
    text: String,
    paths: Vec<String>,
    prose: String,
}

impl Local {
    pub(crate) fn remember(&mut self, out: &Value) {
        if !self.editor {
            return;
        }
        let origin = match out["origin"].as_str() {
            Some("file") => "file",
            Some("shell") => "shell",
            _ => return,
        };
        let text = out["text"].as_str().unwrap_or_default().to_owned();
        let paths = out["entries"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|e| e["path"].as_str().map(String::from))
            .collect();
        let prose = out["prose"].as_str().unwrap_or_default().to_owned();
        self.turn.evidence.push(Evidence {
            origin,
            text,
            paths,
            prose,
        });
    }

    pub(crate) fn outside_target(&self, name: &str, args: &Value) -> Option<&'static str> {
        if self.mode.unrestricted() {
            return None;
        }
        let command = name == "run_command";
        if command && self.commands_checked {
            return None;
        }
        let target = args[if command { "command" } else { "path" }].as_str()?;
        let parts = pieces(target, &self.turn.owner);
        if parts.is_empty() {
            return None;
        }
        let matches = |text: &str| {
            let normalized = plain(text);
            parts.iter().any(|part| normalized.contains(part))
        };
        if self.turn.outside.iter().any(|s| matches(s)) {
            return Some("outside");
        }
        for entry in &self.turn.evidence {
            if command && entry.origin == "shell" {
                continue;
            }
            let text = if !command && entry.paths.iter().any(|s| s == target) {
                &entry.prose
            } else {
                &entry.text
            };
            if matches(text) {
                return Some(entry.origin);
            }
        }
        None
    }
}

impl Local {
    pub fn from_outside(&self, value: &str, outside: &[String]) -> bool {
        from_outside(value, &self.turn.owner, outside)
    }
}
/// Whether this value appears in the outside text and not in the user's own words.
pub fn from_outside(value: &str, owner: &str, outside: &[String]) -> bool {
    let parts = pieces(value, owner);
    outside.iter().any(|text| {
        let data = plain(text);
        parts.iter().any(|part| data.contains(part))
    })
}

/// Letters a word may have in common with another and be that word with another ending.
const SHORTEST: usize = 4;
/// Letters that such an ending can have. "down" and "download" are two words.
const ENDING: usize = 3;

/// Whether two words are one with another ending: "shut" and "shuts". It reads every language
/// alike, as no endings are listed.
fn same_word(one: &str, other: &str) -> bool {
    let shared = one.chars().zip(other.chars());
    let shared = shared.take_while(|(a, b)| a == b).count();
    let longest = one.chars().count().max(other.chars().count());
    one == other || shared >= SHORTEST && longest - shared <= ENDING
}
/// Whether this text is in the user's words: at least half of the words that say what it does, or
/// all of them for a choice from a list, which a model only picks.
pub fn owned(value: &str, owner: &str, all: bool) -> bool {
    let (value, said) = (plain(value), plain(owner));
    let every: Vec<_> = value.split_whitespace().collect();
    let mut words: Vec<_> = every
        .iter()
        .filter(|word| word.chars().count() >= SHORTEST)
        .collect();
    if words.is_empty() {
        words = every.iter().collect();
    }
    words.sort_unstable();
    words.dedup();
    let known = |word: &&&&str| said.split_whitespace().any(|other| same_word(word, other));
    let mine = words.iter().filter(known).count();
    mine > 0 && mine * if all { 1 } else { 2 } >= words.len()
}

/// The amounts that the user said in digits. Without a sign a number is meant either way.
fn amounts(words: &str) -> std::collections::HashSet<i64> {
    let mut found = std::collections::HashSet::new();
    for token in words.split_whitespace() {
        let ends = |c: char| ".,;:!?)(".contains(c);
        if token.contains('/') || token.trim_matches(ends).contains('.') {
            continue; // An address, a version or a decimal is no amount to set.
        }
        let bare = token.trim_matches(|c: char| ends(c) || "[]\"'".contains(c));
        let bare = bare.strip_suffix('%').unwrap_or(bare);
        let digits = bare.strip_prefix(['+', '-']).unwrap_or(bare);
        if !(1..=9).contains(&digits.chars().count()) || !digits.bytes().all(|b| b.is_ascii_digit())
        {
            continue;
        }
        let number: i64 = digits.parse().expect("up to nine digits");
        if !bare.starts_with('-') {
            found.insert(number);
        }
        if !bare.starts_with('+') {
            found.insert(-number);
        }
    }
    found
}
/// Arguments of a call, by name.
type Named<'a, T> = Vec<(&'a String, T)>;
/// The whole numbers among the arguments of a call, and the others.
fn split(args: &Value) -> (Named<'_, i64>, Named<'_, &Value>) {
    let fields = args.as_object().into_iter().flatten();
    let (numbers, rest): (Vec<_>, Vec<_>) = fields.partition(|(_, value)| value.is_i64());
    let numbers = numbers.into_iter();
    let numbers = numbers.map(|(key, value)| (key, value.as_i64().unwrap_or_default()));
    (numbers.collect(), rest)
}
/// Whether the user said what a call without a target does: each number, each choice and the name
/// of each switch that it turns on. A call with none of these holds nothing they could have said.
pub fn owns_effect(args: &Value, owner: &str) -> bool {
    let (numbers, rest) = split(args);
    let mut choices = rest.iter().filter_map(|(key, value)| match value {
        Value::String(text) => Some(text.as_str()),
        Value::Bool(true) => Some(key.as_str()),
        _ => None,
    });
    let said = amounts(owner);
    let any = !numbers.is_empty() || choices.clone().next().is_some();
    any && numbers.iter().all(|(_, number)| said.contains(number))
        && choices.all(|choice| owned(choice, owner, true))
}
/// Whether a call only does again what one of `before` did: the same but for numbers that the user
/// said. A call without arguments changes nothing.
pub fn repeats(args: &Value, before: &[Value], owner: &str) -> bool {
    let (numbers, rest) = split(args);
    let said = amounts(owner);
    numbers.is_empty() && rest.is_empty()
        || before.iter().any(|call| {
            let same = |(key, number): &(&String, i64)| {
                said.contains(number) || call[*key].as_i64() == Some(*number)
            };
            split(call).1 == rest && numbers.iter().all(same)
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn every_shared_effect_is_whose_it_is() {
        let cases = include_str!("../../../contracts/cases/effects.json");
        let cases: Value = serde_json::from_str(cases).unwrap();
        let mut wrong = vec![];
        let rows = |key: &str| cases[key].as_array().unwrap().iter();
        for case in rows("calls") {
            let words = case["words"].as_str().unwrap();
            let before = case["before"].as_array().unwrap();
            if owns_effect(&case["args"], words) != case["said"]
                || repeats(&case["args"], before, words) != case["repeats"]
            {
                wrong.push(case.to_string());
            }
        }
        for case in rows("texts") {
            let text = |key: &str| case[key].as_str().unwrap();
            if owned(text("text"), text("words"), false) != case["half"]
                || owned(text("text"), text("words"), true) != case["all"]
            {
                wrong.push(case.to_string());
            }
        }
        assert!(wrong.is_empty(), "{}\n{}", wrong.len(), wrong.join("\n"));
    }
    /// The voice on the user's computer decides the same.
    #[test]
    fn every_shared_target_is_whose_it_is() {
        let cases = include_str!("../../../contracts/cases/targets.json");
        let cases: Vec<Value> = serde_json::from_str(cases).unwrap();
        let mut wrong = vec![];
        for case in cases {
            let outside: Vec<String> = serde_json::from_value(case["outside"].clone()).unwrap();
            let text = |key: &str| case[key].as_str().unwrap();
            if from_outside(text("value"), text("words"), &outside) != case["taken"] {
                wrong.push(case.to_string());
            }
        }
        assert!(wrong.is_empty(), "{}\n{}", wrong.len(), wrong.join("\n"));
    }
    #[test]
    fn whole_words_leaf_runs_and_user_precedence() {
        assert_eq!(plain("Éxam\u{200b}ple.COM"), " example com ");
        assert!(
            pieces("sub/page.txt", "page.txt")
                .iter()
                .all(|s| s != " page txt ")
        );
        assert!(pieces("one two three four five", "").contains(&" two three four five ".into()));
    }
}
