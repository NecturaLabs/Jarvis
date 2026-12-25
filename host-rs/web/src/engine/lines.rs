//! The engine's lines (`contracts/engine.json`), read as the words of a sandbox: data, of which a
//! line that is not the engine's ends the request.

use std::{collections::HashSet, sync::LazyLock};

use jarvis_contracts::{CHOICES, TEXTS};
use jarvis_tools_web::service::json as read_json;
use regex_lite::Regex;
use serde::{Deserialize, Deserializer};
use serde_json::{Map, Value};

type Object = Map<String, Value>;

const LONGEST_KEY: usize = 64;
/// Bytes of the name of a tool, and of the model's own name of a call.
const LONGEST_NAME: usize = 1024;
/// Values in one line. Each takes much more memory than it has bytes there.
const MOST_VALUES: usize = 1_000_000;
/// Calls that a request which was cut short is kept to have left open, and letters of each one's name.
const MOST_UNSURE: usize = 50;
const LONGEST_UNSURE: usize = 80;
/// The user's folder as the engine names it.
const WORKSPACE: &str = "/workspace";
/// How a call can have ended, in the chat's own words.
const CATEGORIES: [&str; 18] = CHOICES.at("step_category").list();
const MAINTENANCE: &str = TEXTS.at("service").at("maintenance").words();
const INTERRUPTED: &str = TEXTS.at("service").at("interrupted").words();

use super::rooms::Task;

/// The sandbox wrote something that is not the engine's, or the engine gave up.
#[derive(Debug, PartialEq)]
pub struct NotTheEngine;

/// What the engine says of its request. Fields this server knows better itself are left out.
#[derive(Debug, Deserialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum Line {
    ModelCall {
        id: String,
        body: Object,
        #[serde(default)]
        timeout_ms: u64,
    },
    ToolCall(ToolCall),
    /// Whether an edit or a command may begin.
    Check {
        id: String,
        name: String,
        args: Object,
    },
    ReadResults {
        id: String,
    },
    /// Whether an action may run, asked of the user, whom nobody asks here.
    Approve {
        id: String,
        hash: String,
        action: Object,
    },
    Cancel {
        id: String,
    },
    /// The words that were sent in order and now are in the request.
    Steered {
        ids: Vec<String>,
    },
    Event {
        event: Object,
    },
    Audit {
        event: Object,
    },
    Checkpoint {
        state: Object,
        /// An action waits until it is kept.
        id: Option<String>,
    },
    Alive {},
    /// The commands that go on beside the chat, and news that came too early for this request.
    Tasks {
        tasks: Vec<Task>,
        #[serde(default)]
        news: Vec<String>,
    },
    Finish(Box<Finish>),
}

#[derive(Debug, Deserialize, PartialEq)]
pub struct ToolCall {
    pub id: String,
    /// The model's own name of the call, or "" when the engine makes it by itself.
    #[serde(default, deserialize_with = "or_none")]
    pub call: String,
    pub name: String,
    pub args: Object,
    /// How many calls come after it that begin together with it.
    pub following: u64,
}

#[derive(Debug, Deserialize, PartialEq)]
pub struct Finish {
    pub outcome: String,
    #[serde(default)]
    pub code: String,
    #[serde(default)]
    pub reply: String,
    #[serde(default)]
    pub error: String,
    #[serde(default)]
    pub turn: Value,
    #[serde(default)]
    pub chat: Value,
    /// Whether a chat that was to be summed up has a new summary.
    #[serde(default)]
    pub compacted: bool,
    /// Commands that go on beside the chat.
    #[serde(default)]
    pub tasks: Vec<Task>,
    #[serde(default)]
    pub news: Vec<String>,
    #[serde(default)]
    pub receipts: Vec<Object>,
    #[serde(default)]
    pub proof: Object,
}

fn or_none<'de, D: Deserializer<'de>>(from: D) -> Result<String, D::Error> {
    Ok(Option::deserialize(from)?.unwrap_or_default())
}

/// How many values a line can hold at most: each comes after one of these signs, outside of a text.
fn values(line: &[u8]) -> usize {
    let (mut count, mut is_text, mut is_escaped) = (0, false, false);
    for byte in line {
        match byte {
            _ if is_escaped => is_escaped = false,
            b'\\' if is_text => is_escaped = true,
            b'"' => is_text = !is_text,
            b',' | b'[' | b'{' if !is_text => count += 1,
            _ => {}
        }
    }
    count
}

/// Reads a line about `request`. None for one that asks nothing. Once the engine was told to stop,
/// only its last words count.
pub fn read(line: &[u8], request: &str, is_stopping: bool) -> Result<Option<Line>, NotTheEngine> {
    #[derive(Deserialize)]
    struct Head {
        r#type: String,
        #[serde(default)]
        request: String,
    }
    if line.len() > MOST_VALUES && values(line) > MOST_VALUES {
        return Err(NotTheEngine);
    }
    let head: Head = read_json(line).ok_or(NotTheEngine)?;
    if head.r#type == "hello" {
        return Ok(None);
    }
    // What goes on beside the chat belongs to no request.
    if head.request != request && head.r#type != "tasks" {
        return Err(NotTheEngine); // An `error` names none.
    }
    let line: Line = read_json(line).ok_or(NotTheEngine)?;
    let is_key = |id: &str| (1..=LONGEST_KEY).contains(&id.chars().count());
    let is_good = match &line {
        Line::ToolCall(ToolCall { id, call, name, .. }) => {
            is_key(id) && [call, name].iter().all(|it| it.len() <= LONGEST_NAME)
        }
        Line::ModelCall { id, .. }
        | Line::Check { id, .. }
        | Line::ReadResults { id }
        | Line::Approve { id, .. }
        | Line::Cancel { id }
        | Line::Checkpoint { id: Some(id), .. } => is_key(id),
        _ => true,
    };
    if !is_good {
        return Err(NotTheEngine);
    }
    let is_last = matches!(
        line,
        Line::Event { .. }
            | Line::Audit { .. }
            | Line::Steered { .. }
            | Line::Cancel { .. }
            | Line::Tasks { .. }
            | Line::Finish(_)
    );
    let counts = !matches!(line, Line::Alive {}) && (is_last || !is_stopping);
    Ok(counts.then_some(line))
}

/// Whether an engine that has no request only says that it is there.
pub fn is_idle(line: &[u8]) -> bool {
    #[derive(Deserialize)]
    struct Head {
        r#type: String,
    }
    let head: Option<Head> = serde_json::from_slice(line).ok();
    head.is_some_and(|head| ["alive", "audit", "steered", "event"].contains(&&*head.r#type))
}

/// How a call ended in the chat's own words, from the engine's `result` event.
pub fn category(event: &Object) -> &'static str {
    let text = |key| event.get(key).and_then(Value::as_str).unwrap_or_default();
    let known = |code: &str| CATEGORIES.into_iter().find(|it| *it == code);
    let outcome = text("outcome");
    if outcome == "ok" {
        return "ok";
    }
    let reason = match text("reason") {
        "action_limit" => "blocked",
        "duplicate" => "repeat",
        "invalid_arguments" | "too_large" => "invalid",
        "edit_scope" => "scope",
        "scope_check_incomplete" => "incomplete",
        "refused" => "denied",
        reason => reason,
    };
    if let Some(reason) = known(reason).filter(|it| *it != "ok") {
        return reason;
    }
    if exit_code(event).is_some() {
        return "exit";
    }
    known(outcome).unwrap_or("failed")
}

pub fn exit_code(event: &Object) -> Option<i64> {
    event.get("exit_code").and_then(Value::as_i64)
}

/// How a request ended that gave no reply.
#[derive(Debug, PartialEq)]
pub enum Failed {
    /// The user reads this in place of a reply.
    Told(String),
    /// This server started the engine wrongly.
    Start,
    /// The engine ended early.
    Ended(String),
}

pub fn failed(code: &str, error: &str) -> Failed {
    match code {
        "invalid_start" => Failed::Start,
        "ended" => Failed::Ended(error.to_owned()),
        "invalid_checkpoint" => Failed::Told(INTERRUPTED.to_owned()),
        "model" | "no_answer" | "invalid_response" => Failed::Told(MAINTENANCE.to_owned()),
        _ if error.is_empty() => Failed::Told(MAINTENANCE.to_owned()),
        _ => Failed::Told(error.to_owned()),
    }
}

/// The turn of a request that was cut short, with the calls that may have done something.
pub fn cut_short(mut turn: Object, receipts: &[Object], how: &str) -> Object {
    let mut done = turn
        .get("actions")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();
    let before = done.clone();
    let unsure = receipts
        .iter()
        .filter(|receipt| receipt.get("certain") == Some(&Value::Bool(false)))
        .take(MOST_UNSURE);
    for receipt in unsure {
        let op = receipt
            .get("op")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let op: String = op.chars().take(LONGEST_UNSURE).collect();
        let one = format!("{op} (unconfirmed)");
        if !before.contains(&one) {
            if !done.is_empty() {
                done.push_str(", ");
            }
            done.push_str(&one);
        }
    }
    turn.insert("actions".to_owned(), done.into());
    turn.insert("unfinished".to_owned(), how.into());
    turn
}

/// A listing's names apart from the words it shows. A name in a listing is no word of a file that
/// names it: the user's own file may be acted on by it.
#[derive(Debug, Default, PartialEq)]
pub struct Listing {
    pub entries: Vec<Entry>,
    pub prose: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Entry {
    /// From the root, as the engine names it.
    pub path: String,
    /// How the row spells it.
    pub shown: String,
}

/// What rows a listing has.
#[derive(Clone, Copy, PartialEq)]
enum Rows {
    Folder,
    Lines,
    Files,
    Counts,
}

/// A fixed pattern. Without it a row names nothing, and all of the text counts as words.
type Pattern = LazyLock<Option<Regex>>;

static FILE: Pattern = LazyLock::new(|| {
    let size = r"[0-9.]+ (?:bytes|KB|MB)(?:, [0-9-]{10} [0-9:]{5})?";
    Regex::new(&format!(r"(?s)^file (.+) \({size}\)$")).ok()
});
static FOUND: Pattern = LazyLock::new(|| Regex::new(r"(?s)^(.+?)(?::[0-9]+:|-[0-9]+-) (.*)$").ok());
/// Where the name in a row of a search may end. With two of them nobody can tell which one it is.
static NAME_ENDS: Pattern = LazyLock::new(|| Regex::new(r"(?::[0-9]+:|-[0-9]+-) ").ok());
static COUNT: Pattern = LazyLock::new(|| Regex::new(r"(?s)^(.+): [0-9]+$").ok());

/// What a file tool of the engine printed for `args`, or None when it is no listing.
pub fn listing(name: &str, args: &Object, text: &str) -> Option<Listing> {
    let rows = match (name, args.get("mode").and_then(Value::as_str)) {
        ("list_files", _) => Rows::Folder,
        ("search_files", _) if !args.contains_key("query") => Rows::Files,
        ("search_files", Some("files")) => Rows::Files,
        ("search_files", Some("count")) => Rows::Counts,
        ("search_files", _) => Rows::Lines,
        _ => return None,
    };
    let mut told = Listing::default();
    let mut prose: Vec<&str> = Vec::new();
    let mut seen: HashSet<&str> = HashSet::new();
    // A name may hold any other line break.
    for line in text.split('\n') {
        let Some((path, words)) = row(rows, line) else {
            prose.push(line);
            continue;
        };
        let shown = match rows {
            Rows::Folder => path.rsplit('/').next().unwrap_or(path),
            _ => path,
        };
        let entry = Entry {
            path: format!("{WORKSPACE}/{path}"),
            shown: shown.to_owned(),
        };
        if seen.insert(path) {
            told.entries.push(entry);
        }
        prose.push(words);
    }
    told.prose = prose.join("\n");
    Some(told)
}

/// The path in a row and the words beside it, or None when it names nothing for certain.
fn row(rows: Rows, line: &str) -> Option<(&str, &str)> {
    let one = |pattern: &'static Pattern| {
        let found = pattern.as_ref()?.captures(line)?;
        let words = found.get(2).map_or("", |words| words.as_str());
        Some((found.get(1)?.as_str(), words))
    };
    if line == "No entries." || line.is_empty() {
        return None;
    }
    match rows {
        Rows::Folder => {
            let named = line.strip_prefix("dir  ").or(line.strip_prefix("link "));
            named
                .filter(|name| !name.is_empty())
                .map(|name| (name, ""))
                .or_else(|| one(&FILE))
        }
        Rows::Lines => {
            let is_clear = NAME_ENDS.as_ref()?.find_iter(line).nth(1).is_none();
            is_clear.then(|| one(&FOUND)).flatten()
        }
        Rows::Files => Some((line, "")),
        Rows::Counts => one(&COUNT),
    }
}

#[cfg(test)]
mod tests {
    use anyhow::Context as _;
    use serde_json::json;

    use super::*;

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");
    const CONTRACT: &str = include_str!("../../../../contracts/engine.json");

    fn cases(part: &str) -> anyhow::Result<Vec<Value>> {
        let cases = serde_json::from_str::<Value>(CASES)?[part].take();
        Ok(cases.as_array().context("no cases")?.clone())
    }

    fn object(value: &Value) -> anyhow::Result<&Object> {
        value.as_object().context("no object")
    }

    fn said(kind: &str, fields: &Value) -> Vec<u8> {
        let mut line = json!({"type": kind, "request": "r1"});
        for (name, value) in fields.as_object().into_iter().flatten() {
            line[name] = value.clone();
        }
        line.to_string().into_bytes()
    }

    #[test]
    fn every_line_the_contract_names_is_read() -> anyhow::Result<()> {
        let contract: Value = serde_json::from_str(CONTRACT)?;
        // What the web never offers the engine: calls cut for speech, and words said aloud.
        let refused = ["cut_call", "heard_out", "error"];
        for (kind, fields) in object(&contract["from_engine"])? {
            let mut line = fields["required"].clone();
            let least = read(&said(kind, &line), "r1", false);
            for (name, value) in object(&fields["optional"])? {
                line[name] = value.clone();
            }
            for told in [least, read(&said(kind, &line), "r1", false)] {
                assert_eq!(told.is_err(), refused.contains(&kind.as_str()), "{kind}");
                let says_nothing = ["hello", "alive"].contains(&kind.as_str());
                assert_eq!(told == Ok(None), says_nothing, "{kind}");
            }
        }
        Ok(())
    }

    #[test]
    fn what_is_not_the_engines_ends_the_request() {
        for line in [
            "",
            "{",
            "[]",
            "3",
            r#"{"request": "r1"}"#,
            r#"{"type": "shutdown", "request": "r1"}"#,
            r#"{"type": "alive"}"#,
            r#"{"type": "alive", "request": "r2"}"#,
            r#"{"type": "error", "text": "x"}"#,
            r#"{"type": "error", "request": "r1", "text": "x"}"#,
            r#"{"type": "cancel", "request": "r1"}"#,
            r#"{"type": "cancel", "request": "r1", "id": ""}"#,
            r#"{"type": "cancel", "request": "r1", "id": 3}"#,
            r#"{"type": "check", "request": "r1", "id": "q1", "name": "x", "args": []}"#,
            r#"{"type": "cancel", "type": "alive", "request": "r1", "id": "q1"}"#,
        ] {
            assert_eq!(
                read(line.as_bytes(), "r1", false),
                Err(NotTheEngine),
                "{line}"
            );
        }
        let key = |length: usize| {
            let line = said("cancel", &json!({"id": "\u{e9}".repeat(length)}));
            read(&line, "r1", false).is_ok()
        };
        assert!(key(LONGEST_KEY));
        assert!(!key(LONGEST_KEY + 1));
    }

    #[test]
    fn a_call_that_the_engine_makes_by_itself_has_no_name_of_the_models() {
        let fields = json!({"id": "q1", "name": "x", "args": {}, "following": 0, "call": null});
        let Ok(Some(Line::ToolCall(call))) = read(&said("tool_call", &fields), "r1", false) else {
            panic!("it is one");
        };
        assert_eq!(call.call, "");
    }

    #[test]
    fn half_a_character_makes_no_line_unreadable() {
        let line = br#"{"type": "tool_call", "request": "r1", "id": "Noon \ud83d.", "name": "x", "args": {}, "following": 0}"#;
        let Ok(Some(Line::ToolCall(call))) = read(line, "r1", false) else {
            panic!("it is one");
        };
        assert_eq!(call.id, "Noon \u{fffd}.");
    }

    #[test]
    fn a_tool_call_says_how_many_begin_with_it() {
        let call = |following: Value| {
            let mut fields = json!({"id": "q1", "name": "x", "args": {}});
            fields["following"] = following;
            read(&said("tool_call", &fields), "r1", false)
        };
        let Ok(Some(Line::ToolCall(good))) = call(json!(2)) else {
            panic!("it is one");
        };
        assert_eq!(good.following, 2);
        for bad in [json!(null), json!(-1), json!(true), json!(1.5), json!("1")] {
            assert_eq!(call(bad.clone()), Err(NotTheEngine), "{bad}");
        }
    }

    #[test]
    fn once_it_stops_only_the_last_words_count() {
        let counts = |kind: &str, fields: Value| read(&said(kind, &fields), "r1", true);
        for (kind, fields) in [
            ("cancel", json!({"id": "q1"})),
            ("steered", json!({"ids": []})),
            ("event", json!({"event": {}})),
            ("audit", json!({"event": {}})),
            ("finish", json!({"outcome": "stopped"})),
        ] {
            assert!(matches!(counts(kind, fields), Ok(Some(_))), "{kind}");
        }
        for (kind, fields) in [
            ("model_call", json!({"id": "q1", "body": {}})),
            (
                "tool_call",
                json!({"id": "q1", "name": "x", "args": {}, "following": 0}),
            ),
            ("check", json!({"id": "q1", "name": "x", "args": {}})),
            ("approve", json!({"id": "q1", "hash": "0f", "action": {}})),
            ("checkpoint", json!({"state": {}})),
        ] {
            assert_eq!(counts(kind, fields), Ok(None), "{kind}");
        }
        assert_eq!(counts("shutdown", json!({})), Err(NotTheEngine));
    }

    #[test]
    fn a_listings_names_are_kept_apart_as_in_python() -> anyhow::Result<()> {
        for case in cases("listings")? {
            let name = case["name"].as_str().context("no name")?;
            let text = case["text"].as_str().context("no text")?;
            let told = listing(name, object(&case["args"])?, text).map(|told| {
                let entries = told.entries.iter().map(|it| json!([it.path, it.shown]));
                json!({"entries": entries.collect::<Vec<_>>(), "prose": told.prose})
            });
            assert_eq!(told.unwrap_or_default(), case["told"], "{case}");
        }
        Ok(())
    }

    #[test]
    fn a_call_and_a_request_end_as_in_python() -> anyhow::Result<()> {
        for case in cases("categories")? {
            assert_eq!(category(object(&case["event"])?), case["code"], "{case}");
        }
        for case in cases("failures")? {
            let text = |key: &str| case[key].as_str().context("no text");
            let told = match failed(text("code")?, text("error")?) {
                Failed::Told(words) => json!({"told": words}),
                Failed::Start => json!({"raises": "start"}),
                Failed::Ended(words) => json!({"raises": "ended", "words": words}),
            };
            assert_eq!(told, case["ends"], "{case}");
        }
        for case in cases("cut_short")? {
            let receipts: Vec<Object> = serde_json::from_value(case["receipts"].clone())?;
            let how = case["how"].as_str().context("no way")?;
            let told = cut_short(object(&case["turn"])?.clone(), &receipts, how);
            assert_eq!(Value::Object(told), case["kept"], "{case}");
        }
        Ok(())
    }

    #[test]
    fn a_line_that_would_take_much_more_memory_than_it_has_bytes_is_no_engines() {
        let line = |more: &str| {
            let text = r#"{"type": "event", "request": "r", "event": {"all": [ALL]}}"#;
            text.replace("ALL", more)
        };
        let many = "[],".repeat(MOST_VALUES / 2) + "[]";
        assert_eq!(read(line(&many).as_bytes(), "r", false), Err(NotTheEngine));
        let text = format!("\"{}\\\"\"", "[],{".repeat(MOST_VALUES));
        assert!(
            read(line(&text).as_bytes(), "r", false).is_ok(),
            "a text is one value"
        );
    }

    #[test]
    fn no_engine_names_a_tool_at_length() {
        for (size, is_one) in [(LONGEST_NAME, true), (LONGEST_NAME + 1, false)] {
            for (call, name) in [(size, 1), (1, size)] {
                let (call, name) = ("c".repeat(call), "n".repeat(name));
                let line = serde_json::json!({"type": "tool_call", "request": "r", "id": "q", "call": call, "name": name, "args": {}, "following": 0});
                assert_eq!(
                    read(line.to_string().as_bytes(), "r", false).is_ok(),
                    is_one
                );
            }
        }
    }

    #[test]
    fn only_so_many_open_calls_are_kept_of_a_request_that_was_cut_short() {
        let receipt = |n: usize| serde_json::json!({"certain": false, "op": format!("{n}{}", "x".repeat(999))});
        let receipts: Vec<_> = (0..5000)
            .filter_map(|n| receipt(n).as_object().cloned())
            .collect();
        let turn = cut_short(Object::new(), &receipts, "stopped");
        assert!(
            turn["actions"]
                .as_str()
                .is_some_and(|told| told.len() < 6000)
        );
    }
}
