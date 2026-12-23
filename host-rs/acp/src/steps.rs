//! What Jarvis does during a request, in lines beside its reply: the calls it made, how each ended, and
//! how a long answer goes on. As `jarvis_host/activity.py` words them.

use std::time::{Duration, Instant};

use jarvis_contracts::Json;
use jarvis_program::{pyjson::is_printable, raw::Raw};
use serde_json::Value;

use crate::said::{ACP, LIMITS, WAITS, say};

const STEPS: Json = ACP.at("steps");
const PROGRESS: Json = ACP.at("progress");
const TARGETS: [&str; 7] = ACP.at("targets").list();
const LONGEST_STEP: usize = LIMITS.at("step_characters").whole();
const LONGEST_SHOWN: usize = LIMITS.at("shown_characters").whole();
const LONGEST_TARGET: usize = LIMITS.at("target_characters").whole();
const STILL_AT_IT: Duration = Duration::from_secs(WAITS.at("still_at_it_s").whole() as u64);
/// The calls that carry the reply, whose words the app shows already.
const REPLIES: [&str; 2] = ["reply", "no_action"];

/// How far an answer is.
#[derive(Clone, Debug)]
pub struct Progress {
    /// "thinking", "reply" or the tool whose call is written.
    pub doing: String,
    pub tokens: u64,
    /// Tokens in a second.
    pub rate: f64,
}

/// One line of printable characters.
pub fn plain(words: &str) -> String {
    let printable = |letter| if is_printable(letter) { letter } else { ' ' };
    let words: String = words.chars().map(printable).collect();
    words.split_whitespace().collect::<Vec<_>>().join(" ")
}

/// `words` in no more than so many characters, the last a mark when something was cut.
fn cut(words: String, most: usize) -> String {
    match words.char_indices().nth(most - 1) {
        Some((at, _)) if words[at..].chars().nth(1).is_some() => format!("{}…", &words[..at]),
        _ => words,
    }
}

fn short(words: &str) -> String {
    cut(plain(words), LONGEST_SHOWN)
}

/// `str(value)`, and "" for a value that is not there.
fn text(entry: &Value, name: &str) -> String {
    match &entry[name] {
        Value::String(words) => words.clone(),
        Value::Null if entry.get(name).is_none() => String::new(),
        other => Raw::line(&other.to_string()).map_or_else(String::new, Raw::text),
    }
}

/// `bool(value)`.
fn is_true(value: &Value) -> bool {
    Raw::line(&value.to_string()).is_some_and(Raw::is_true)
}

fn action(entry: &Value) -> String {
    let op = text(entry, "op");
    let words = short(&op.strip_prefix("spotify_").unwrap_or(&op).replace('_', " "));
    let mut letters = words.chars();
    let first = letters.next().map(char::to_uppercase);
    first.into_iter().flatten().chain(letters).collect()
}

/// What a call works on: a path, an address or a query, else its first words.
fn target(args: &Value) -> String {
    let Some(args) = args.as_object() else {
        return String::new();
    };
    let named = TARGETS.iter().filter_map(|name| args.get(*name));
    let mut words = named.chain(args.values()).filter_map(Value::as_str);
    let found = words.find(|words| !jarvis_settings::words::strip(words).is_empty());
    found.map_or_else(String::new, |words| cut(short(words), LONGEST_TARGET))
}

/// The line of an event of the audit log, or `None` for one that is no step.
pub fn line(entry: &Value) -> Option<String> {
    let event = entry["event"].as_str()?;
    if REPLIES.iter().any(|reply| entry["op"] == *reply) {
        return None;
    }
    let because = |words: Json, why: &str| {
        let why = short(&text(entry, why));
        say(words, &[("action", &action(entry)), ("why", &why)])
    };
    let ended = match event {
        "tool_call" if entry["verdict"] == "deny" => because(STEPS.at("refused"), "reason"),
        "tool_call" => {
            let (action, target) = (action(entry), target(&entry["args"]));
            let line = match target.as_str() {
                "" => action,
                target => say(STEPS.at("call"), &[("action", &action), ("target", target)]),
            };
            return Some(cut(line, LONGEST_STEP) + "\n");
        }
        "tool_result" => result(entry),
        "tool_failed" => because(STEPS.at("failed"), "error"),
        "tool_denied" => because(STEPS.at("refused"), "reason"),
        "tool_rejected" => because(STEPS.at("rejected"), "reason"),
        "tool_uncertain" => because(STEPS.at("uncertain"), "reason"),
        _ => return None,
    };
    let first = ended.split(is_line_end).next().unwrap_or_default();
    let line = say(STEPS.at("end"), &[("words", first)]);
    Some(cut(line, LONGEST_STEP) + "\n")
}

fn result(entry: &Value) -> String {
    let words = if entry.get("text").is_none() && entry.get("text_sha256").is_some() {
        let op = entry
            .get("op")
            .map_or("a tool".into(), |_| text(entry, "op"));
        say(STEPS.at("not_kept"), &[("op", &op)])
    } else {
        short(&text(entry, "text"))
    };
    match () {
        () if is_true(&entry["ok"]) => words,
        () if is_true(&entry["acted"]) => say(STEPS.at("unclean"), &[("words", &words)]),
        () => say(STEPS.at("undone"), &[("words", &words)]),
    }
}

/// Where `str.splitlines` ends a line.
fn is_line_end(letter: char) -> bool {
    matches!(letter, '\n'..='\r' | '\u{1c}'..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}')
}

/// Says how a long answer goes on: when the work changes, and now and then meanwhile.
#[derive(Default)]
pub struct Pace {
    doing: String,
    said: Option<Instant>,
}

impl Pace {
    /// The line for this, if one is due.
    pub fn line(&mut self, progress: &Progress) -> Option<String> {
        let is_soon = self.said.is_some_and(|said| said.elapsed() < STILL_AT_IT);
        if self.doing == progress.doing && is_soon {
            return None;
        }
        self.doing.clone_from(&progress.doing);
        self.said = Some(Instant::now());
        let is_reply = REPLIES.contains(&progress.doing.as_str());
        (!is_reply).then(|| told(progress) + "\n")
    }
}

/// `progress_label` of `activity.py`.
fn told(progress: &Progress) -> String {
    let what = match progress.doing.as_str() {
        "thinking" => PROGRESS.at("thinking").words().to_owned(),
        call => {
            let call = short(&call.replace('_', " "));
            say(PROGRESS.at("call"), &[("what", &call)])
        }
    };
    let tokens = match progress.tokens {
        few @ 0..1000 => few.to_string(),
        many => format!("{:.1}k", many as f64 / 1000.0),
    };
    let rate = format!("{:.0}", progress.rate);
    let speed = say(PROGRESS.at("speed"), &[("rate", &rate)]);
    let is_fast = progress.rate > 0.0;
    let line = PROGRESS.at(if is_fast { "fast" } else { "line" });
    let with = [("what", &*what), ("tokens", &tokens), ("speed", &speed)];
    say(line, &with)
}
