//! What the user is told of a request's tools, above its reply. `webchat/engine_receipts.py` and the
//! notes of `webchat/verification.py` in Rust.

use std::collections::{BTreeMap, BTreeSet};

use jarvis_contracts::{CHOICES, Json, TEXTS};
use serde_json::{Map, Value, json};

use crate::shown::Shown;

const SAYS: Json = TEXTS.at("receipt");
const LABEL: &str = SAYS.at("label").words();
const KNOWN: Json = SAYS.at("known");
const NO_EDITS: &str = KNOWN.at("no_edits").words();
const EDIT_FAILED: &str = KNOWN.at("edit_failed").words();
const CHANGES_SAVED: &str = KNOWN.at("changes_saved").words();
const UNCERTAIN: &str = KNOWN.at("uncertain").words();
const EDITS_NOT_RUN: &str = SAYS.at("edits_not_run").words();
const EDIT_REFUSED: &str = SAYS.at("edit_refused").words();
const COMMAND_FAILED: &str = SAYS.at("command_failed").words();
const EXIT_STATUS: &str = SAYS.at("exit_status").words();
const TIMED_OUT: &str = SAYS.at("timed_out").words();
const COMMAND_REFUSED: &str = SAYS.at("command_refused").words();
const NO_COMMANDS: &str = SAYS.at("no_commands").words();
const NOTHING_MORE: &str = SAYS.at("nothing_more").words();

pub const WRITERS: [&str; 10] = CHOICES.at("web_writers").list();
/// The reasons a note names. Any other refusal is told as one, with its reason in the steps.
const NAMED: [&str; 6] = [
    "failed",
    "invalid",
    "ambiguous",
    "stale",
    "exists",
    "incomplete",
];

/// How the calls of one request ended, as far as the user should know it with the reply.
#[derive(Default)]
pub struct Receipts {
    /// The tools that change something.
    acting: BTreeSet<String>,
    /// What did not go through, by its file, and why.
    edits: BTreeMap<String, String>,
    /// In the order in which each command first ran.
    commands: Vec<(String, Ran)>,
    pub wrote: bool,
    acted: bool,
    read: bool,
    uncertain: bool,
}

/// How a command ended the last time.
#[derive(Clone, PartialEq)]
struct Ran {
    state: String,
    why: String,
}

impl Ran {
    fn new(state: &str, why: impl Into<String>) -> Self {
        Self {
            state: state.to_owned(),
            why: why.into(),
        }
    }
}

impl Receipts {
    pub fn new(acting: impl IntoIterator<Item = String>) -> Self {
        Self {
            acting: acting.into_iter().collect(),
            ..Self::default()
        }
    }

    /// Which of the tools beside the engine change something.
    pub fn acts(&mut self, acting: impl IntoIterator<Item = String>) {
        self.acting = acting.into_iter().collect();
    }

    /// Notes how one call ended. `code` is one of the chat's own words for it.
    pub fn ended(
        &mut self,
        name: &str,
        args: &Map<String, Value>,
        code: &str,
        exit_code: Option<i64>,
    ) {
        let text = |key| args.get(key).and_then(Value::as_str).unwrap_or_default();
        self.uncertain = code == "uncertain";
        let is_ok = code == "ok";
        if name == "run_command" {
            self.ran(text("command"), how_it_ran(code, exit_code));
            return;
        }
        if name == "write_file" {
            let path = text("path");
            if is_ok {
                self.edits.remove(path);
            } else {
                self.edits.insert(path.to_owned(), code.to_owned());
            }
        }
        if is_ok {
            self.wrote |= WRITERS.contains(&name);
            self.acted |= self.acting.contains(name);
            self.read |= name == "read_file";
        }
    }

    fn ran(&mut self, command: &str, how: Ran) {
        match self.commands.iter_mut().find(|(ran, _)| ran == command) {
            Some((_, last)) => *last = how,
            None => self.commands.push((command.to_owned(), how)),
        }
    }

    /// What a checkpoint keeps, for `restore`.
    pub fn kept(&self) -> Value {
        let commands: Map<_, _> = self
            .commands
            .iter()
            .map(|(command, ran)| (command.clone(), json!([ran.state, ran.why])))
            .collect();
        let flags = [
            ("wrote", self.wrote),
            ("acted", self.acted),
            ("read", self.read),
            ("uncertain", self.uncertain),
        ];
        let set = flags.into_iter().filter(|(_, is_set)| *is_set);
        let flags: Map<_, _> = set
            .map(|(name, is_set)| (name.to_owned(), is_set.into()))
            .collect();
        json!({"edits": self.edits, "commands": commands, "flags": flags})
    }

    /// Takes back what `kept` gave before a restart.
    pub fn restore(&mut self, kept: &Value) {
        for (path, why) in kept["edits"].as_object().into_iter().flatten() {
            if let Some(why) = why.as_str() {
                self.edits.insert(path.clone(), why.to_owned());
            }
        }
        for (command, ended) in kept["commands"].as_object().into_iter().flatten() {
            if let Some([Value::String(state), Value::String(why)]) =
                ended.as_array().map(Vec::as_slice)
            {
                self.ran(command, Ran::new(state, why));
            }
        }
        let has = |name| kept["flags"].get(name).is_some();
        self.wrote |= has("wrote");
        self.acted |= has("acted");
        self.read |= has("read");
        self.uncertain |= has("uncertain");
    }

    /// The reply under the notes of the engine's tools and those of the profile's (`beside`).
    /// `is_checked` says that a page was looked at, which the notes beside then judge.
    pub fn told(
        &self,
        shown: &Shown,
        reply: &str,
        beside: &[String],
        is_checked: bool,
    ) -> anyhow::Result<String> {
        let mut notes: Vec<String> = Vec::new();
        if self.uncertain && !beside.iter().any(|note| note == UNCERTAIN) {
            notes.push(UNCERTAIN.to_owned());
        }
        self.edit_notes(&mut notes);
        self.command_notes(&mut notes);
        let others = beside
            .iter()
            .filter(|note| ![CHANGES_SAVED, NO_EDITS].contains(&note.as_str()));
        notes.extend(others.cloned());
        if !is_checked && self.commands.is_empty() {
            if self.wrote {
                notes.push(CHANGES_SAVED.to_owned());
            } else if self.read && notes.is_empty() && !self.acted {
                notes.push(NO_EDITS.to_owned());
            }
        }
        with_notes(shown, reply, &notes)
    }

    fn edit_notes(&self, notes: &mut Vec<String>) {
        let why: BTreeSet<_> = self.edits.values().map(String::as_str).collect();
        let (named, others): (Vec<_>, Vec<_>) = why.into_iter().partition(|it| NAMED.contains(it));
        if named.contains(&"failed") {
            notes.push(EDIT_FAILED.to_owned());
        }
        let not_run: Vec<_> = named.into_iter().filter(|it| *it != "failed").collect();
        if !not_run.is_empty() {
            notes.push(EDITS_NOT_RUN.replace("{why}", &not_run.join(", ")));
        }
        if !others.is_empty() {
            notes.push(EDIT_REFUSED.to_owned());
        }
    }

    fn command_notes(&self, notes: &mut Vec<String>) {
        let ended_with = |state: &str| -> Vec<&str> {
            let ran = self.commands.iter().filter(|(_, ran)| ran.state == state);
            ran.map(|(_, ran)| ran.why.as_str()).collect()
        };
        let failed = ended_with("failed");
        if !failed.is_empty() {
            notes.push(COMMAND_FAILED.to_owned());
            let known = failed.into_iter().filter(|why| says_how_it_ended(why));
            notes.extend(known.map(str::to_owned));
        }
        let refused = ended_with("blocked");
        if !refused.is_empty() {
            notes.push(COMMAND_REFUSED.to_owned());
            if refused.contains(&"scope") {
                notes.push(NO_COMMANDS.to_owned());
            }
        }
    }
}

fn how_it_ran(code: &str, exit_code: Option<i64>) -> Ran {
    match (code, exit_code) {
        ("ok", _) => Ran::new("verified", ""),
        (_, Some(exit)) => Ran::new("failed", EXIT_STATUS.replace("{code}", &exit.to_string())),
        ("timeout", None) => Ran::new("failed", TIMED_OUT),
        ("failed" | "uncertain" | "cancelled", None) => Ran::new("failed", ""),
        (why, None) => Ran::new("blocked", why),
    }
}

/// Whether `why` is a sentence of `how_it_ran`. A checkpoint may hold anything in its place.
fn says_how_it_ended(why: &str) -> bool {
    let status = EXIT_STATUS
        .split_once("{code}")
        .and_then(|(before, after)| why.strip_prefix(before)?.strip_suffix(after));
    why == TIMED_OUT
        || status.is_some_and(|code| {
            let digits = code.strip_prefix('-').unwrap_or(code);
            !digits.is_empty() && digits.bytes().all(|digit| digit.is_ascii_digit())
        })
}

/// The reply with the server's own notes above it, and no echo of them in it.
fn with_notes(shown: &Shown, reply: &str, notes: &[String]) -> anyhow::Result<String> {
    let clean = shown.without_echoes(reply)?;
    Ok(if notes.is_empty() {
        if clean.is_empty() && clean != reply {
            NOTHING_MORE.to_owned()
        } else {
            clean
        }
    } else {
        let said = notes.join(" ");
        let gap = if clean.is_empty() { "" } else { "\n\n" };
        format!("{LABEL}{said}{gap}{clean}")
    })
}

#[cfg(test)]
mod tests {
    use anyhow::Context as _;

    use super::*;

    fn cases(file: &str) -> anyhow::Result<Value> {
        let folder = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/cases");
        Ok(serde_json::from_slice(&std::fs::read(format!(
            "{folder}/{file}"
        ))?)?)
    }

    /// `tests/test_webchat_engine_cases.py` holds Python to the same.
    #[test]
    fn a_reply_says_what_its_tools_came_to_as_python_says_it() -> anyhow::Result<()> {
        let shown = Shown::new(serde_json::from_value(cases("shown.json")?["told"].take())?)?;
        let list = |value: &Value| -> anyhow::Result<Vec<String>> {
            Ok(serde_json::from_value(value.clone())?)
        };
        for case in cases("web_engine.json")?["receipts"]
            .as_array()
            .context("no cases")?
        {
            let mut receipts = Receipts::new(list(&case["acting"])?);
            for call in case["ended"].as_array().context("no calls")? {
                let name = call[0].as_str().context("no name")?;
                let args = call[1].as_object().context("no arguments")?;
                let code = call[2].as_str().context("no code")?;
                receipts.ended(name, args, code, call[3].as_i64());
            }
            let mut again = Receipts::new(list(&case["acting"])?);
            again.restore(&receipts.kept());
            for one in [receipts, again] {
                let reply = case["reply"].as_str().context("no reply")?;
                let told = one.told(
                    &shown,
                    reply,
                    &list(&case["beside"])?,
                    case["checked"] == true,
                )?;
                assert_eq!(told, case["told"], "{case}");
            }
        }
        Ok(())
    }
}
