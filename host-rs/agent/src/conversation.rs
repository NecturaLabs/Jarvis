//! The conversation that a front goes on with: its turns, a summary of the older ones and what they cost
//! (`jarvis/memory.py`). The model reads all of it with every request, so it has a room in tokens. What does
//! not fit goes: first the work behind the oldest turns, then the oldest turns.
//!
//! A turn whose reply drew on words from outside is data for good, and so is a summary of one. The mark ends
//! only when the conversation is forgotten.

use std::{
    path::Path,
    sync::LazyLock,
    time::{SystemTime, UNIX_EPOCH},
};

use jarvis_program::words::fill;
use jarvis_records::{bytes, is_session};
use jarvis_system::state::{State, Unread};
use regex::Regex;
use serde_json::{Map, Value, json};

use crate::room::cost;

/// The latest turns, which no summary takes in.
const RECENT: usize = 2;
/// How far the work is left out, of the room that there is, so that it is not left out at each request.
const SHED_TO: f64 = 0.75;
const VERSION: u64 = 1;
/// Of the thinking behind a reply, what a later request reads.
pub const LONGEST_THOUGHT: usize = 1500;
/// Seconds since 1970 after any real time.
const LATEST: f64 = 1e11;
const ROLES: [&str; 3] = ["assistant", "tool", "user"];
/// Where words come from that are only a list of what runs on the PC.
const LISTING: &str = "process";
const UNKNOWN: &str = "outside";

static SAID: LazyLock<Value> = LazyLock::new(|| {
    let replies: Value = serde_json::from_str(jarvis_contracts::REPLIES).expect("they are JSON");
    replies["memory"].clone()
});
static ADDED: LazyLock<[String; 4]> = LazyLock::new(|| {
    let texts: Value =
        serde_json::from_str(include_str!("../../../contracts/texts.json")).expect("they are JSON");
    let said = |name: &str| {
        texts["request"][name]
            .as_str()
            .unwrap_or_default()
            .to_owned()
    };
    let added = said("added");
    [
        added.replace("The user", "The owner"),
        added,
        said("note").replace("the user", "the owner"),
        said("heard_more"),
    ]
});
static PRIVATE: LazyLock<Vec<String>> = LazyLock::new(|| {
    let gate: Value =
        serde_json::from_str(include_str!("../../../contracts/gate.json")).expect("they are JSON");
    let names = gate["origins"]["private"].as_array().into_iter().flatten();
    names.filter_map(Value::as_str).map(str::to_owned).collect()
});

/// A sentence of `memory` in `contracts/replies.json`.
pub fn said(name: &str) -> &'static str {
    SAID[name].as_str().unwrap_or_default()
}

/// What the conversation of the voice and the chat says of how a turn was asked and answered.
pub(crate) fn marks() -> impl Iterator<Item = &'static str> {
    let marks = ["answered", "asked"].map(|marks| SAID[marks].as_object());
    let marks = marks.into_iter().flatten().flat_map(Map::values);
    marks.filter_map(Value::as_str)
}

fn inert(text: &str) -> String {
    text.replace('<', "&lt;").replace('>', "&gt;")
}

fn as_data(origin: &str, text: &str) -> String {
    format!("<data origin=\"{origin}\">{}</data>", inert(text))
}

/// One request and the reply to it.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct Exchange {
    pub request: String,
    pub reply: String,
    /// What was done, and what the look-ups asked for.
    pub actions: String,
    pub looked: String,
    /// Where words from outside in the reply came from. Empty when it is the model's own.
    pub outside: String,
    /// It read what is the user's own, such as a file.
    pub is_private: bool,
    /// The calls and what they brought, as the model read them last.
    pub work: Vec<Value>,
    /// The first of the thinking behind the reply.
    pub thought: String,
    /// Seconds since 1970, or 0 when that is not known.
    pub when: f64,
    pub name: String,
    /// What the conversation that the voice and the chat share says of it, as it was read.
    pub said: String,
    pub answered: String,
}

impl Exchange {
    /// A name that no other turn has.
    pub fn new_name() -> String {
        bytes::random::<8>()
            .map(|random| bytes::hex(&random))
            .unwrap_or_default()
    }

    /// The messages the model reads of it.
    pub fn messages(&self) -> Vec<Value> {
        let mut messages = self.bare();
        messages.splice(1..1, self.work.iter().cloned());
        messages
    }

    /// The same without its work: the request and the reply.
    pub fn bare(&self) -> Vec<Value> {
        let looked = match &*self.looked {
            "" => String::new(),
            looked => fill(said("looked_up"), &[("looked", looked)]),
        };
        let written = format!("{looked}{}", self.reply);
        let reply = match &*self.outside {
            "" => written,
            origin => as_data(origin, &written),
        };
        let mut last = answer(&self.actions, &reply);
        if !self.thought.is_empty() && self.outside.is_empty() {
            last["reasoning_content"] = (*self.thought).into();
        }
        vec![json!({"role": "user", "content": self.request}), last]
    }

    pub fn cost(&self) -> u64 {
        self.messages().iter().map(cost).sum()
    }

    /// Leaves its work out. What the user added while it ran joins the request.
    fn shed(&mut self) {
        for message in std::mem::take(&mut self.work) {
            let words = message["content"].as_str().unwrap_or_default();
            if message["role"] == "user" && ADDED.iter().any(|added| words.starts_with(added)) {
                self.request += "\n";
                self.request += words;
            }
        }
    }

    /// As the engine takes a turn.
    pub fn told(&self) -> Value {
        let mut row = self.kept();
        row["request"] = self.bare()[0]["content"].clone();
        if !self.outside.is_empty() {
            row["thought"] = "".into();
        }
        row
    }

    fn kept(&self) -> Value {
        json!({
            "request": self.request, "reply": self.reply, "actions": self.actions,
            "outside": self.outside, "at": 0.0, "private": self.is_private, "looked": self.looked,
            "work": self.work, "said": self.said, "answered": self.answered, "when": self.when,
            "thought": self.thought, "uid": self.name,
        })
    }

    /// Of a file. Its marks never say less than its work shows.
    fn of(kept: &Value) -> Self {
        let text = |name: &str| text(&kept[name]);
        let channel = |name: &str, known: &str| {
            let channel = kept[name].as_str().unwrap_or_default();
            let is_known = SAID[known].get(channel).is_some();
            if is_known {
                channel.to_owned()
            } else {
                String::new()
            }
        };
        static NAME: LazyLock<Regex> =
            LazyLock::new(|| Regex::new(r"\A[0-9a-f]{16}\z").expect("a pattern"));
        let when = kept["when"]
            .as_f64()
            .filter(|when| *when > 0.0 && *when < LATEST);
        let name = kept["uid"].as_str().filter(|name| NAME.is_match(name));
        let mut turn = Self {
            request: text("request"),
            reply: text("reply"),
            actions: text("actions"),
            looked: text("looked"),
            outside: origin(&text("outside")),
            is_private: kept["private"] == true,
            work: work(&kept["work"]),
            thought: text("thought").chars().take(LONGEST_THOUGHT).collect(),
            when: when.unwrap_or_default(),
            name: name.unwrap_or_default().to_owned(),
            said: channel("said", "asked"),
            answered: channel("answered", "asked"),
        };
        let origins = origins(&turn.work);
        if ["", LISTING].contains(&&*turn.outside) {
            let other = origins.iter().find(|origin| *origin != LISTING);
            if let Some(origin) = other.or(origins.first()) {
                turn.outside.clone_from(origin);
            }
        }
        turn.is_private |= origins.iter().any(|origin| PRIVATE.contains(origin));
        turn
    }
}

/// `str(value)` of what a file holds in place of a text; nothing where it is not there.
fn text(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::String(text) => text.clone(),
        other => other.to_string(),
    }
}

fn origin(name: &str) -> String {
    let is_plain = |byte: u8| byte.is_ascii_lowercase() || byte == b'_';
    let is_name = name.len() <= 32 && name.bytes().all(is_plain);
    if is_name { name } else { UNKNOWN }.to_owned()
}

/// The origins that results name around what is data, the first seen first.
fn origins(work: &[Value]) -> Vec<String> {
    static WRAPPED: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r#"<data origin="([a-z_]{1,32})">"#).expect("a pattern"));
    let results = work.iter().filter(|message| message["role"] == "tool");
    let mut found: Vec<String> = Vec::new();
    for result in results {
        let words = result["content"].as_str().unwrap_or_default();
        for (_, [origin]) in WRAPPED.captures_iter(words).map(|found| found.extract()) {
            if !found.iter().any(|known| known == origin) {
                found.push(origin.to_owned());
            }
        }
    }
    found
}

/// The messages of a file that a turn may have, each with its own fields alone.
fn work(kept: &Value) -> Vec<Value> {
    let messages = kept.as_array().into_iter().flatten().filter_map(|message| {
        let role = message["role"]
            .as_str()
            .filter(|role| ROLES.contains(role))?;
        let mut own = json!({"role": role, "content": message["content"].as_str()?});
        if role == "tool" {
            own["tool_call_id"] = text(&message["tool_call_id"]).into();
        }
        let calls = message["tool_calls"].as_array().into_iter().flatten();
        let calls: Vec<Value> = calls
            .filter(|call| role == "assistant" && call.is_object())
            .map(|call| {
                let function = &call["function"];
                json!({"id": text(&call["id"]), "type": "function", "function": {
                    "name": text(&function["name"]), "arguments": text(&function["arguments"]),
                }})
            })
            .collect();
        if !calls.is_empty() {
            own["tool_calls"] = calls.into();
        }
        Some(own)
    });
    let mut messages: Vec<Value> = messages.collect();
    messages.truncate(whole(&messages));
    messages
}

/// How many messages there are up to the last call whose results all came back. A server may refuse a call
/// without its result, or a result without its call.
pub fn whole(messages: &[Value]) -> usize {
    let (mut end, mut waiting) = (0, Vec::<String>::new());
    for (at, message) in messages.iter().enumerate() {
        let calls = message["tool_calls"]
            .as_array()
            .filter(|calls| !calls.is_empty());
        match (message["role"].as_str(), calls) {
            (Some("assistant"), Some(calls)) => {
                waiting = calls.iter().map(|call| text(&call["id"])).collect();
            }
            (Some("tool"), _) => {
                let id = text(&message["tool_call_id"]);
                if !waiting.contains(&id) {
                    break;
                }
                waiting.retain(|one| *one != id);
            }
            _ => {}
        }
        if waiting.is_empty() {
            end = at + 1;
        }
    }
    end
}

fn answer(done: &str, reply: &str) -> Value {
    let done = if done.is_empty() {
        said("nothing_done")
    } else {
        done
    };
    let words = fill(said("done"), &[("done", done)]) + reply;
    json!({"role": "assistant", "content": words})
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Conversation {
    /// The tokens that it may take.
    pub budget: u64,
    pub turns: Vec<Exchange>,
    pub summary: String,
    pub is_summary_outside: bool,
    pub is_summary_private: bool,
    /// The session that its transcript has.
    pub session: String,
    /// What only the conversation of the voice and the chat has in its file. It is kept as it was read.
    rest: Map<String, Value>,
}

impl Conversation {
    /// An empty one with so many tokens of room.
    pub fn new(budget: u64) -> Self {
        Self {
            budget,
            ..Self::default()
        }
    }

    pub fn clear(&mut self) {
        *self = Self::new(self.budget);
    }

    pub fn is_empty(&self) -> bool {
        self.turns.is_empty() && self.summary.is_empty()
    }

    /// Whether anything in it came from outside, but from these origins.
    pub fn holds_outside_but(&self, origins: &[&str]) -> bool {
        let is_other =
            |turn: &Exchange| !turn.outside.is_empty() && !origins.contains(&&*turn.outside);
        self.is_summary_outside || self.turns.iter().any(is_other)
    }

    pub fn holds_private(&self) -> bool {
        self.is_summary_private || self.turns.iter().any(|turn| turn.is_private)
    }

    /// The summary as the model reads it, or nothing without one.
    pub fn summed_up(&self) -> Vec<Value> {
        if self.summary.is_empty() {
            return Vec::new();
        }
        let words = if self.is_summary_outside {
            as_data("memory", &self.summary)
        } else {
            self.summary.clone()
        };
        vec![
            json!({"role": "user", "content": format!("{}{words}", said("summary"))}),
            answer("", said("noted")),
        ]
    }

    pub fn messages(&self) -> Vec<Value> {
        let turns = self.turns.iter().flat_map(Exchange::messages);
        self.summed_up().into_iter().chain(turns).collect()
    }

    pub fn cost(&self) -> u64 {
        self.messages().iter().map(cost).sum()
    }

    /// What of it fits, and it stays as it is.
    pub fn fitted(&self) -> Self {
        let mut fitted = self.clone();
        if fitted.is_over() {
            fitted.drop_to_fit(false);
        }
        fitted
    }

    pub fn is_over(&self) -> bool {
        self.cost() > self.budget
    }

    /// How many of the oldest turns a summary takes in: enough to leave half of the room free.
    pub fn to_fold(&self) -> usize {
        let most = self.turns.len().saturating_sub(RECENT);
        let mut excess = i128::from(self.cost()) - i128::from(self.budget / 2);
        let mut count = 0;
        for turn in &self.turns[..most] {
            count += 1;
            excess -= i128::from(turn.cost());
            if excess <= 0 {
                break;
            }
        }
        count
    }

    /// Puts a summary in the place of the oldest turns.
    pub fn fold(&mut self, count: usize, summary: &str) {
        let folded = self.turns.drain(..count.min(self.turns.len()));
        for turn in folded {
            self.is_summary_outside |= !turn.outside.is_empty();
            self.is_summary_private |= turn.is_private;
        }
        self.summary = jarvis_settings::words::strip(summary).to_owned();
    }

    /// Three quarters of the room.
    pub fn shed_to(&self) -> u64 {
        (self.budget as f64 * SHED_TO) as u64
    }

    /// Leaves out the work of the oldest turns until it costs no more than `most`. The latest keeps its own
    /// while all fits with it. Returns how many turns lost theirs.
    pub fn shed_work(&mut self, most: u64) -> usize {
        let (mut shed, last) = (0, self.turns.len().saturating_sub(1));
        for at in 0..self.turns.len() {
            if self.cost() <= most {
                break;
            }
            if self.turns[at].work.is_empty() || (at == last && !self.is_over()) {
                continue;
            }
            self.turns[at].shed();
            shed += 1;
        }
        shed
    }

    /// Leaves out work, then the oldest turns, then the summary, until it fits, and returns how many turns
    /// went. With `spare` it goes further at once, so the next requests begin as this one does. The latest
    /// turn stays, and is cut when it is too long by itself.
    pub fn drop_to_fit(&mut self, spare: bool) -> usize {
        self.shed_work(self.budget);
        let room = if spare && self.is_over() {
            self.shed_to()
        } else {
            self.budget
        };
        let mut dropped = 0;
        while self.turns.len() > 1
            && (self.is_over() || (self.turns.len() > RECENT && self.cost() > room))
        {
            self.turns.remove(0);
            dropped += 1;
        }
        if self.is_over() {
            self.summary.clear();
            (self.is_summary_outside, self.is_summary_private) = (false, false);
        }
        if !self.turns.is_empty() && self.is_over() {
            self.cut_latest();
        }
        dropped
    }

    /// Cuts the latest turn where it is longest, until it fits.
    fn cut_latest(&mut self) {
        let last = self.turns.len() - 1;
        self.turns[last].shed();
        let note = said("cut");
        let note_length = note.chars().count();
        let length = |text: &str| text.chars().count();
        let is_reply_longer = length(&self.turns[last].reply) > length(&self.turns[last].request);
        for is_reply in [is_reply_longer, !is_reply_longer] {
            let over = self.cost().saturating_sub(self.budget);
            let turn = &mut self.turns[last];
            let part = if is_reply {
                &mut turn.reply
            } else {
                &mut turn.request
            };
            let length = length(part);
            if over == 0 || length <= 2 * note_length {
                continue;
            }
            let letters = over as usize * jarvis_operations::INDEX.answer.token_characters;
            let keep = length
                .saturating_sub(letters + note_length)
                .max(note_length);
            *part = part.chars().take(keep).chain(note.chars()).collect();
        }
    }

    /// Writes it to a file for the user alone.
    pub fn save(&self, path: &Path) -> std::io::Result<()> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH);
        let turns: Vec<Value> = self.turns.iter().map(Exchange::kept).collect();
        let rest = |name: &str, usual: Value| self.rest.get(name).cloned().unwrap_or(usual);
        let file = json!({
            "summary": self.summary,
            "summary_outside": self.is_summary_outside,
            "summary_private": self.is_summary_private,
            "saved_at": now.unwrap_or_default().as_secs_f64(),
            "revision": rest("revision", "".into()),
            "turns": turns,
            "views": rest("views", json!({})),
            "budgets": rest("budgets", json!({})),
            "session": self.session,
            "era": rest("era", "".into()),
            "version": VERSION,
        });
        State {
            path,
            version: VERSION,
        }
        .write(&file)
    }

    /// Goes on from one that was saved. A damaged one is set aside. False when there is none to go on from.
    pub fn load(&mut self, path: &Path) -> bool {
        let state = State {
            path,
            version: VERSION,
        };
        let read = match state.read() {
            Ok(Some(read)) => read,
            Ok(None) | Err(Unread::Unreadable(_) | Unread::Newer) => return false,
        };
        let turns = read.get("turns").and_then(Value::as_array);
        let turns = turns.into_iter().flatten().filter(|turn| turn.is_object());
        let is = |name: &str| read.get(name) == Some(&true.into());
        let session = read.get("session").and_then(Value::as_str);
        self.turns = turns.map(Exchange::of).collect();
        self.summary = text(read.get("summary").unwrap_or(&Value::Null));
        self.is_summary_outside = is("summary_outside");
        self.is_summary_private = is("summary_private");
        self.session = session
            .filter(|name| is_session(name))
            .unwrap_or_default()
            .to_owned();
        let own = ["revision", "views", "budgets", "era"];
        self.rest = own
            .iter()
            .filter_map(|name| Some(((*name).to_owned(), read.get(*name)?.clone())))
            .collect();
        !self.is_empty()
    }
}
