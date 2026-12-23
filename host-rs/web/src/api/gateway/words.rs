//! What the user said in the request that a model call is part of. The web filters judge the
//! computer's look-ups by it (ADR 0079). `request_words` in `gateway_filter.py` has the same rules, and
//! `contracts/cases/request_words.json` what both find. `Recent` keeps them for a few minutes, they go to
//! the Python server with the question for a turn, and are in no log.

use serde_json::value::RawValue;

use crate::api::known::{Known, all};

/// As much as the filters' question has room for.
const LONGEST: usize = 4000;

/// All that the user said since the last finished answer. Of long words the beginning and the end.
pub fn request_words(messages: &RawValue) -> String {
    let mut said: Vec<String> = Vec::new();
    let mut is_answered = false;
    all(messages, |message| {
        let known = Known::read(message.get().as_bytes(), &["role", "content", "tool_calls"]);
        let Ok(message) = known else { return true };
        match message.get("role").and_then(string).as_deref() {
            Some("user") => {
                if std::mem::take(&mut is_answered) {
                    said.clear();
                }
                said.extend(message.get("content").map(text));
            }
            Some("assistant") => {
                let calls = message.get("tool_calls").map_or("", RawValue::get);
                let calls = calls.strip_prefix('[').map(str::trim_ascii_start);
                is_answered |= calls.is_none_or(|calls| calls.starts_with(']'));
            }
            _ => {}
        }
        true
    });
    said.retain(|words| !words.is_empty());
    shortened(said.join("\n"))
}

fn string(raw: &RawValue) -> Option<String> {
    serde_json::from_str(raw.get()).ok()
}

/// A message's words, without its pictures.
fn text(content: &RawValue) -> String {
    if let Some(words) = string(content) {
        return words;
    }
    let mut texts = Vec::new();
    all(content, |part| {
        let part = Known::read(part.get().as_bytes(), &["text"]);
        texts.extend(part.ok().and_then(|part| string(part.get("text")?)));
        true
    });
    texts.join("\n")
}

fn shortened(words: String) -> String {
    let letters = words.chars().count();
    if letters <= LONGEST {
        return words;
    }
    let at = |letter: usize| words.char_indices().nth(letter).map_or(0, |(at, _)| at);
    let half = LONGEST / 2;
    format!("{}\n{}", &words[..at(half)], &words[at(letters - half)..])
}

#[cfg(test)]
mod tests {
    use serde_json::{Value, json, value::to_raw_value};

    use super::*;

    #[test]
    fn the_words_are_found_as_the_shared_cases_say() {
        let cases = include_str!("../../../../../contracts/cases/request_words.json");
        let cases: Value = serde_json::from_str(cases).unwrap();
        for case in cases["cases"].as_array().unwrap() {
            let mut messages = case["messages"].clone();
            let mut words = case["words"].as_str().unwrap_or_default().to_owned();
            if let Some(times) = case["repeat"].as_u64() {
                let times = usize::try_from(times).unwrap();
                let long = messages[0]["content"].as_str().unwrap().repeat(times);
                messages[0]["content"] = json!(long);
                words = words.repeat(times);
            }
            if case["shortened"] == true {
                words = format!("{0}\n{0}", "é".repeat(LONGEST / 2));
            }
            let messages = to_raw_value(&messages).unwrap();
            assert_eq!(request_words(&messages), words, "{}", case["name"]);
        }
    }
}
