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
use regex::{Captures, Regex};
use serde_json::{Map, Value, json};

use crate::{room::cost, turn::Turn};

/// The latest turns, which no summary takes in.
const RECENT: usize = 2;
/// How far the work is left out, of the room that there is, so that it is not left out at each request.
const SHED_TO: f64 = 0.75;
const VERSION: u64 = 1;
/// Of the thinking behind a reply, what a later request reads.
pub const LONGEST_THOUGHT: usize = 1500;
/// Characters of what the look-ups of a request asked for.
const MOST_LOOKED: usize = 900;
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

/// What begins the user's own words that joined a request.
pub(crate) fn added() -> &'static str {
    &ADDED[0]
}

/// What begins words that were heard in PC audio while it ran.
pub(crate) fn heard_more() -> &'static str {
    &ADDED[3]
}

/// What the conversation of the voice and the chat says of how a turn was asked and answered.
pub(crate) fn marks() -> impl Iterator<Item = &'static str> {
    let marks = ["answered", "asked"].map(|marks| SAID[marks].as_object());
    let marks = marks.into_iter().flatten().flat_map(Map::values);
    marks.filter_map(Value::as_str)
}

pub(crate) fn inert(text: &str) -> String {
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
    /// In the voice's own conversation, how it was asked and answered (`contracts/replies.json`).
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

    /// What a request did, with nothing else of it.
    pub(crate) fn did(turn: &Turn) -> Self {
        let actions: Vec<_> = turn.earlier.iter().chain(&turn.actions).cloned().collect();
        Self {
            actions: actions.join("; "),
            looked: newest(&turn.looked),
            ..Self::default()
        }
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
        let answered = if self.reply.is_empty() {
            String::new()
        } else {
            mark("answered", &self.answered)
        };
        let written = format!("{looked}{}", self.reply);
        let reply = match &*self.outside {
            "" => written,
            origin => as_data(origin, &written),
        };
        let mut last = answer(&self.actions, &(answered + &reply));
        if !self.thought.is_empty() && self.outside.is_empty() {
            last["reasoning_content"] = (*self.thought).into();
        }
        let asked = mark("asked", &self.said) + &self.request;
        vec![json!({"role": "user", "content": asked}), last]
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

    /// What tells it apart in a file. One that was saved without a name has one of its words.
    fn mark(&self) -> String {
        if !self.name.is_empty() {
            return self.name.clone();
        }
        let words = [&*self.reply, &self.actions, &self.looked].join("\0");
        bytes::hex(&bytes::sha256(words.as_bytes())[..8])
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

/// The newest look-ups that fit, each of them whole.
fn newest(looked: &[String]) -> String {
    let fits = |from: &usize| looked[*from..].join("; ").chars().count() <= MOST_LOOKED;
    let from = (0..looked.len()).find(fits).unwrap_or(looked.len());
    looked[from..].join("; ")
}

/// How a turn was asked or answered, as the model reads it. Nothing where that is not known.
fn mark(what: &str, channel: &str) -> String {
    let words = SAID[what].get(channel).and_then(Value::as_str);
    words.map_or_else(String::new, |words| format!("({words}) "))
}

/// A written reply without its Markdown, its lines joined as sentences (`plain_words`).
fn plain_words(text: &str) -> String {
    static PATTERNS: LazyLock<[Regex; 5]> = LazyLock::new(|| {
        [
            r"(?m)^[ \t]*(?:```|~~~).*$",
            r"(?m)^[ \t]*\|?[ \t]*:?-{2,}.*$",
            r"(?m)^[ \t]*\|(.+?)\|?[ \t]*$",
            r"(?m)^\s{0,3}(?:#{1,6}|[-*+]|\d+[.)]|>)\s+",
            r"\[([^\]]+)\]\([^)]*\)",
        ]
        .map(|pattern| Regex::new(pattern).expect("a pattern"))
    });
    static EMPHASIS: LazyLock<fancy_regex::Regex> = LazyLock::new(|| {
        let pattern = r"(\*{1,3}|`+|(?<!\w)_{1,3})(\S(?:.*?\S)?)\1(?!\w)";
        fancy_regex::Regex::new(pattern).expect("a pattern")
    });
    let [fence, rule, row, line_mark, link] = &*PATTERNS;
    let text = fence.replace_all(text, "");
    let text = rule.replace_all(&text, "");
    let text = row.replace_all(&text, |row: &Captures<'_>| {
        let cells = row[1].split('|').map(str::trim);
        let cells: Vec<_> = cells.filter(|cell| !cell.is_empty()).collect();
        cells.join(", ")
    });
    let text = line_mark.replace_all(&text, "");
    let mut text = link.replace_all(&text, "$1").into_owned();
    for _ in 0..3 {
        text = EMPHASIS.replace_all(&text, "$2").into_owned(); // one inside another
    }
    let lines = text.lines().map(str::trim).filter(|line| !line.is_empty());
    let lines: Vec<_> = lines.collect();
    let joined = lines.iter().enumerate().map(|(at, line)| {
        let is_ended = at + 1 == lines.len() || line.ends_with(['.', '!', '?', ':', ';', ',']);
        if is_ended {
            (*line).to_owned()
        } else {
            format!("{line}.")
        }
    });
    joined.collect::<Vec<_>>().join(" ")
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
    /// Which save of its file this is, and which conversation, for whoever shares the file (`shared.rs`).
    pub(crate) revision: String,
    pub(crate) era: String,
    /// Seconds since 1970 of that save, or 0 for none.
    pub(crate) saved_at: f64,
}

impl Conversation {
    /// An empty one with so many tokens of room.
    pub fn new(budget: u64) -> Self {
        Self {
            budget,
            ..Self::default()
        }
    }

    /// Forgets all of it. Its file is still the one that was read or written last.
    pub fn clear(&mut self) {
        let before = std::mem::take(self);
        *self = Self {
            budget: before.budget,
            revision: before.revision,
            era: before.era,
            saved_at: before.saved_at,
            ..Self::default()
        };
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

    /// Keeps of the reply to a request only what was heard of it, unless a summary has it already.
    pub(crate) fn was_heard(&mut self, name: &str, reply: String) {
        let mut turns = self.turns.iter_mut();
        if let Some(turn) = turns.find(|turn| turn.name == name && !name.is_empty()) {
            turn.reply = reply;
            turn.work.clear();
        }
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
        self.save_at(path, now.unwrap_or_default().as_secs_f64())
    }

    pub(crate) fn save_at(&self, path: &Path, at: f64) -> std::io::Result<()> {
        let turns: Vec<Value> = self.turns.iter().map(Exchange::kept).collect();
        // Python reads what is empty here, too, and an earlier version filled it.
        let file = json!({
            "summary": self.summary,
            "summary_outside": self.is_summary_outside,
            "summary_private": self.is_summary_private,
            "saved_at": at,
            "revision": self.revision,
            "turns": turns,
            "views": {},
            "budgets": {},
            "session": self.session,
            "era": self.era,
            "version": VERSION,
        });
        state(path).write(&file)
    }

    /// Goes on from one that was saved. A damaged one is set aside. False when there is none to go on from.
    pub fn load(&mut self, path: &Path) -> bool {
        let read = match state(path).read() {
            Ok(Some(read)) => read,
            Ok(None) | Err(Unread::Unreadable(_) | Unread::Newer) => return false,
        };
        *self = Self::of(&read, self.budget);
        !self.is_empty()
    }

    fn of(read: &Map<String, Value>, budget: u64) -> Self {
        let turns = read.get("turns").and_then(Value::as_array);
        let turns = turns.into_iter().flatten().filter(|turn| turn.is_object());
        let is = |name: &str| read.get(name) == Some(&true.into());
        let words = |name: &str| read.get(name).and_then(Value::as_str).unwrap_or_default();
        let saved_at = read.get("saved_at").and_then(Value::as_f64);
        let session = words("session");
        Self {
            budget,
            turns: turns.map(Exchange::of).collect(),
            summary: text(read.get("summary").unwrap_or(&Value::Null)),
            // One from before files said this is the user's and Jarvis's own words.
            is_summary_outside: !matches!(
                read.get("summary_outside"),
                None | Some(Value::Bool(false))
            ),
            is_summary_private: is("summary_private"),
            session: if is_session(session) {
                session.into()
            } else {
                String::new()
            },
            revision: words("revision").into(),
            era: words("era").into(),
            saved_at: saved_at.unwrap_or_default(),
        }
    }

    /// The voice's own conversation, as its file has it. An earlier version shared the file with a chat
    /// window, with a summary for each when they had not the same room, and replies that were written.
    pub fn of_the_voice(read: &Map<String, Value>, budget: u64) -> Self {
        let mut all = Self::of(read, budget);
        let own = read.get("views").map(|views| &views["voice"]);
        if let Some(own) = own.filter(|own| !text(&own["summary"]).is_empty()) {
            let upto = text(&own["upto"]);
            if let Some(at) = all.turns.iter().position(|turn| turn.mark() == upto) {
                all.turns.drain(..=at);
                all.summary = text(&own["summary"]);
                all.is_summary_outside =
                    !matches!(own["outside"], Value::Null | Value::Bool(false));
                all.is_summary_private = own["private"] == true;
            }
        }
        for turn in all.turns.iter_mut().filter(|turn| turn.answered == "chat") {
            turn.reply = plain_words(&turn.reply);
        }
        all
    }

    /// Leaves out what holds words from outside or of the user's files, and returns how much went.
    pub(crate) fn drop_outside(&mut self) -> usize {
        let before = self.turns.len();
        self.turns
            .retain(|turn| turn.outside.is_empty() && !turn.is_private);
        let gone = before - self.turns.len();
        if self.summary.is_empty() || !(self.is_summary_outside || self.is_summary_private) {
            return gone;
        }
        self.summary.clear();
        (self.is_summary_outside, self.is_summary_private) = (false, false);
        gone + 1
    }
}

pub(crate) fn state(path: &Path) -> State<'_> {
    State {
        path,
        version: VERSION,
    }
}
