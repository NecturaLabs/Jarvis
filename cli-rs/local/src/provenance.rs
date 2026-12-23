//! Whose words the target of a call is in (`jarvis-grounding`).

use crate::Local;
use jarvis_grounding::{Side, Unsaid};
use serde_json::{Map, Value};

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
        let unsaid = Unsaid::new(Side::Client, target, &self.turn.owner);
        if unsaid.is_empty() {
            return None;
        }
        let matches = |text: &str| unsaid.is_in(text);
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
    let unsaid = Unsaid::new(Side::Client, value, owner);
    !unsaid.is_empty() && outside.iter().any(|text| unsaid.is_in(text))
}

/// Whether this text is in the user's words: at least half of the words that say what it does, or
/// all of them for a choice from a list, which a model only picks.
pub fn owned(value: &str, owner: &str, all: bool) -> bool {
    jarvis_grounding::owned(Side::Client, value, owner, all)
}

/// The arguments of a call by name: none when it gave none.
fn named(args: &Value) -> Map<String, Value> {
    args.as_object().cloned().unwrap_or_default()
}

/// Whether the user said what a call without a target does.
pub fn owns_effect(args: &Value, owner: &str) -> bool {
    jarvis_grounding::owns_effect(Side::Client, &named(args), owner)
}

/// Whether a call only does again what one of `before` did.
pub fn repeats(args: &Value, before: &[Value], owner: &str) -> bool {
    let before: Vec<_> = before.iter().map(named).collect();
    jarvis_grounding::repeats(Side::Client, &named(args), &before, owner)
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
}
