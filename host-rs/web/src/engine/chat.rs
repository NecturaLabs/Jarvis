//! A chat as the engine reads it, and what the chat keeps of a request, with the parts of
//! `webchat/turn_memory.py` and `jarvis/memory.py` that it needs.
//!
//! What came from outside or from private files is marked so on every turn. A mark is never lost
//! because a turn is too long or a kept turn says less of itself than its results show.

use std::{
    collections::{BTreeSet, HashSet},
    io,
};

use jarvis_contracts::{CHOICES, LIMITS, TEXTS};
use serde::Serialize;
use serde_json::{Map, Value, json};

use super::typed;
use crate::words::is_space;

type Object = Map<String, Value>;

/// Bytes of one kept turn, as Python writes JSON. The engine sums up what the model cannot read at once, so
/// this only keeps one turn from filling the disk.
const MOST_KEPT: usize = LIMITS.at("kept_turn").at("bytes").whole();
/// Bytes of kept turns that one request carries, the newest first. The engine reads lines of 64 MiB.
const MOST_SENT: usize = 24 * 1024 * 1024;
const LONGEST_SUMMARY: usize = 16 * 1024;
const MOST_FOLDED: u64 = 10_000;
const LONGEST_THOUGHT: usize = 1500;
/// Of what was done and looked at, in a turn that is kept by its marks alone.
const LONGEST_MARK: usize = 256;
const MOST_TOUCHED: usize = 50;
const LONGEST_PATH: usize = 256;
const MOST_GROUPS: usize = 32;
/// A hash, as the engine names a history.
const LONGEST_TRIED: usize = 64;
/// Seconds since 1970 past any real save.
const LATEST: f64 = 1e11;

const MOST_TODOS: usize = LIMITS.at("todo").at("items").whole();
const LONGEST_TODO: usize = LIMITS.at("todo").at("characters").whole();
const TODO_STATUS: [&str; 3] = CHOICES.at("todo_status").names();
const ADDED: &str = TEXTS.at("request").at("added").words();

/// Outside text of an earlier request.
const REMEMBERED: &str = "memory";
/// ... all of it lists of running programs, which may still be stopped by their number.
const REMEMBERED_LISTING: &str = "memory-process";
/// ... all of it from this computer (`ON_THE_PC`).
const REMEMBERED_OWN: &str = "memory-own";
/// ... some of it private.
const REMEMBERED_PRIVATE: &str = "memory-private";
const LISTING: &str = "process";
const ON_THE_PC: [&str; 5] = ["file", "shell", LISTING, "os_skill", "plugin_skill"];
const CHANNELS: [&str; 3] = ["voice", "chat", "scheduled"];
/// Where the text came from that is the user's own.
pub const PRIVATE: [&str; 4] = ["file", "shell", "pc_audio", "transcript"];

const UNRECORDED: &str = "stopped by the user before it finished; what it did was not recorded";

/// What is left out of a turn that is too long.
const WORK: [&str; 5] = [
    "work",
    "work_summary",
    "work_through",
    "work_metrics",
    "activity",
];

/// A request of a chat and its reply.
pub struct Exchange {
    pub request: String,
    pub reply: String,
    pub is_stopped: bool,
    /// What `kept_turn` gave of it, or the Python worker.
    pub memory: Option<Object>,
}

/// A turn as `start.chat.data` holds it.
#[derive(Default, Serialize)]
struct Turn {
    request: String,
    reply: String,
    actions: String,
    outside: String,
    at: f64,
    private: bool,
    looked: String,
    work: Vec<Value>,
    said: String,
    answered: String,
    when: f64,
    thought: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    uid: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    unfinished: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    work_summary: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    work_through: Option<u64>,
}

/// `start.chat.data`: the turns that are not folded yet, the summary of the others, and what is `known` of
/// the chat beside them (`known`).
pub fn data(turns: &[Exchange], summary: Option<&Value>, known: &Object) -> anyhow::Result<Object> {
    let mut data = summed_up(turns, summary)?;
    for name in ["touched", "groups"] {
        if let Some(value) = known.get(name) {
            data.insert(name.to_owned(), value.clone());
        }
    }
    Ok(data)
}

fn summed_up(turns: &[Exchange], summary: Option<&Value>) -> anyhow::Result<Object> {
    let turns = turns
        .iter()
        .zip(sent(turns))
        .map(|(turn, memory)| serde_json::to_value(remembered(turn, memory.as_ref())))
        .collect::<Result<Vec<_>, _>>()?;
    let mut data = Object::from_iter([("turns".to_owned(), turns.into())]);
    let Some(mut summary) = summary.and_then(clean_summary) else {
        return Ok(data);
    };
    if summary.contains_key("clear") {
        return Ok(data);
    }
    let named = [
        ("summary", "summary"),
        ("summary_outside", "outside"),
        ("summary_private", "private"),
        ("plan", "todos"),
        ("touched", "touched"),
    ];
    for (name, key) in named {
        let value = summary.remove(key).unwrap_or_else(|| json!([]));
        data.insert(name.to_owned(), value);
    }
    Ok(data)
}

/// What a request notes of the outside and private text in the chat of `data`.
pub fn marks(data: &Object) -> Vec<&'static str> {
    let turns = || objects(data.get("turns"));
    let is_summarized = is_true(data, "summary_outside");
    let outside: HashSet<&str> = turns()
        .filter_map(|turn| turn.get("outside")?.as_str())
        .filter(|origin| !origin.is_empty())
        .collect();
    let mut marks = Vec::new();
    if is_summarized || outside.iter().any(|origin| !ON_THE_PC.contains(origin)) {
        marks.push(REMEMBERED);
    } else if outside.iter().any(|origin| *origin != LISTING) {
        marks.push(REMEMBERED_OWN);
    } else if !outside.is_empty() {
        marks.push(REMEMBERED_LISTING);
    }
    if is_true(data, "summary_private") || turns().any(|turn| is_true(turn, "private")) {
        marks.push(REMEMBERED_PRIVATE);
    }
    marks
}

/// What the chat keeps for its next request beside its turns and its summary: the files that were written, the
/// groups of tools that were loaded, how the model server counts tokens (`token_ratio`), and the history that
/// could not be summed up (`tried`). `chat` is that of a `finish`.
pub fn known(chat: &Value) -> Object {
    clean_known(&json!({
        "touched": chat["data"]["touched"],
        "groups": chat["data"]["groups"],
        "token_ratio": chat["meta"]["token_ratio"],
        "tried": chat["tried"],
    }))
}

/// The same from the chat's file, within its limits.
pub fn clean_known(raw: &Value) -> Object {
    let mut clean = Object::new();
    for (name, most) in [("touched", MOST_TOUCHED), ("groups", MOST_GROUPS)] {
        let names = names(raw.get(name), most);
        if !names.is_empty() {
            clean.insert(name.to_owned(), names.into());
        }
    }
    if let Some(ratio) = raw["token_ratio"].as_f64() {
        clean.insert("token_ratio".to_owned(), ratio.into());
    }
    let is_hash = |it: &&str| {
        it.len() == LONGEST_TRIED && it.bytes().all(|letter| letter.is_ascii_hexdigit())
    };
    if let Some(tried) = raw["tried"].as_str().filter(is_hash) {
        clean.insert("tried".to_owned(), tried.into());
    }
    clean
}

/// A list of names, each cut to its longest. The engine keeps the newest.
fn names(raw: Option<&Value>, most: usize) -> Vec<Value> {
    let all = list(raw).iter().take(most);
    let all = all.filter_map(|name| Some(strip(name.as_str()?)));
    let all = all.filter(|name| !name.is_empty());
    all.map(|name| first(name, LONGEST_PATH).into()).collect()
}

/// The turn of a `finish` as the chat keeps it. When it is too long the work goes that its summary covers, then
/// all of the work. The summary of the work stays.
pub fn kept_turn(told: &Value) -> Option<Object> {
    let mut turn = told.as_object().filter(|turn| !turn.is_empty())?.clone();
    turn.remove("activity"); // The chat keeps the steps itself.
    let work = list(turn.get("work")).iter();
    let work: Vec<_> = work
        .filter(|message| message.is_object())
        .map(typed::message)
        .collect();
    if !work.is_empty() {
        turn.insert("work".to_owned(), work.into());
    }
    if fits(&turn) {
        return Some(turn);
    }
    for is_all in [false, true] {
        if let Some(lean) = without_work(&turn, is_all).filter(fits) {
            return Some(lean);
        }
    }
    turn.retain(|key, _| !WORK.contains(&key.as_str()));
    if fits(&turn) {
        return Some(turn);
    }
    Some(turn_marks(&turn)).filter(|marks| !marks.is_empty())
}

/// A turn whose work was summed up, without what the summary covers, or without any of the work. An empty
/// message stands for what is gone, since a summary always covers one.
fn without_work(turn: &Object, is_all: bool) -> Option<Object> {
    let summary = turn.get("work_summary").and_then(Value::as_str);
    summary.filter(|summary| !summary.is_empty())?;
    let work = list(turn.get("work"));
    let through = turn.get("work_through").and_then(Value::as_u64)?;
    let through = usize::try_from(through).ok()?;
    if through == 0 || through > work.len() {
        return None;
    }
    let left = if is_all { &[] } else { &work[through..] };
    if left
        .first()
        .is_some_and(|message| message["role"] == "tool")
    {
        return None; // The model's server refuses a result without its call.
    }
    let gone = json!({"role": "assistant", "content": ""});
    let mut lean = turn.clone();
    let work: Vec<_> = std::iter::once(gone).chain(left.iter().cloned()).collect();
    lean.insert("work".to_owned(), work.into());
    lean.insert("work_through".to_owned(), 1.into());
    Some(lean)
}

/// Whether a turn is short enough to be kept.
fn fits(turn: &Object) -> bool {
    size(turn) <= MOST_KEPT
}

/// Whether the chat can read the turn again. Python reads none whose time is no number.
pub fn is_readable(turn: &Object) -> bool {
    fits(turn)
        && turn
            .get("at")
            .is_none_or(|at| at.is_number() || at.is_boolean())
}

/// The summary of a `finish` when it now covers turns that the chat still sends. `sent` is what
/// `data` gave the engine: a summary of outside or private text is marked so, whatever the engine
/// says of it.
pub fn kept_summary(told: &Value, sent: &Object) -> Option<Object> {
    let data = told.get("data")?.as_object()?;
    let folded = data.get("summary_upto")?.as_u64().filter(|it| *it > 0)?;
    let covered = usize::try_from(folded).unwrap_or(usize::MAX);
    let is_marked = |summary: &str, turn: &str| {
        is_true(sent, summary)
            || is_true(data, summary)
            || objects(sent.get("turns"))
                .take(covered)
                .any(|it| it.get(turn).is_some_and(is_something))
    };
    let told = |key| data.get(key).cloned().unwrap_or_default();
    Some(Object::from_iter([
        ("summary".to_owned(), told("summary")),
        (
            "outside".to_owned(),
            is_marked("summary_outside", "outside").into(),
        ),
        (
            "private".to_owned(),
            is_marked("summary_private", "private").into(),
        ),
        ("folded".to_owned(), folded.into()),
        ("todos".to_owned(), clean_todos(data.get("plan")).into()),
        ("touched".to_owned(), told("touched")),
    ]))
}

/// A summary from a request or the chat's file, within its limits. `{"clear": true}` takes the
/// one before it away.
pub fn clean_summary(raw: &Value) -> Option<Object> {
    let raw = raw.as_object()?;
    if is_true(raw, "clear") {
        return Some(Object::from_iter([("clear".to_owned(), true.into())]));
    }
    let text = raw.get("summary")?.as_str()?;
    let words = strip(text);
    if words.is_empty() || text.chars().count() > LONGEST_SUMMARY {
        return None;
    }
    let flag = |key| raw.get(key).map_or(Some(false), Value::as_bool);
    let folded = raw.get("folded").map_or(Some(0), Value::as_u64)?;
    if folded > MOST_FOLDED {
        return None;
    }
    let mut clean = Object::from_iter([
        ("summary".to_owned(), words.into()),
        ("outside".to_owned(), flag("outside")?.into()),
        ("private".to_owned(), flag("private")?.into()),
        ("folded".to_owned(), folded.into()),
    ]);
    let todos = clean_todos(raw.get("todos"));
    if !todos.is_empty() {
        clean.insert("todos".to_owned(), todos.into());
    }
    let touched = names(raw.get("touched"), MOST_TOUCHED);
    if !touched.is_empty() {
        clean.insert("touched".to_owned(), touched.into());
    }
    Some(clean)
}

/// The tasks of a kept list that are whole, within the limits every list has.
pub fn clean_todos(rows: Option<&Value>) -> Vec<Value> {
    list(rows)
        .iter()
        .take(MOST_TODOS)
        .filter_map(|row| {
            let status = row.get("status")?.as_str()?;
            let content = row.get("content")?.as_str()?;
            (TODO_STATUS.contains(&status) && !strip(content).is_empty())
                .then(|| json!({"status": status, "content": first(content, LONGEST_TODO)}))
        })
        .collect()
}

/// What must be known of a turn that is too long to keep: where its text came from.
fn turn_marks(kept: &Object) -> Object {
    ["outside", "private", "actions", "looked", "uid"]
        .into_iter()
        .filter_map(|key| {
            let value = kept.get(key).filter(|value| is_something(value))?;
            let value = if matches!(key, "actions" | "looked") {
                first(&said(value), LONGEST_MARK).into()
            } else {
                value.clone()
            };
            Some((key.to_owned(), value))
        })
        .collect()
}

/// What each turn is sent with: the newest whole, as many as fit together, those before them without the work that
/// their own summary covers, and the oldest by their marks.
fn sent(turns: &[Exchange]) -> Vec<Option<Object>> {
    let marks: Vec<Object> = turns
        .iter()
        .map(|turn| turn.memory.as_ref().map(turn_marks).unwrap_or_default())
        .collect();
    let size_of = |marks: &Object| if marks.is_empty() { 0 } else { size(marks) };
    // None once a turn did not fit: no older one is sent whole then.
    let mut room = MOST_SENT.checked_sub(marks.iter().map(size_of).sum());
    let mut sent: Vec<Option<Object>> = turns
        .iter()
        .zip(marks)
        .rev()
        .map(|(turn, marks)| {
            let kept = turn.memory.as_ref()?;
            let after = |room: Option<usize>, kept: &Object| {
                room?.checked_sub(size(kept).saturating_sub(size_of(&marks)))
            };
            let left = after(room, kept);
            if left.is_some() {
                room = left;
                return Some(kept.clone());
            }
            for is_all in [false, true] {
                let lean = without_work(kept, is_all);
                let left = lean.as_ref().and_then(|lean| after(room, lean));
                if left.is_some() {
                    room = left;
                    return lean;
                }
            }
            room = None;
            Some(marks).filter(|marks| !marks.is_empty())
        })
        .collect();
    sent.reverse();
    sent
}

/// A turn as a request starts from it: in the words the chat shows, since an edit there stands, with
/// what was done, looked up and read from the kept turn.
fn remembered(turn: &Exchange, memory: Option<&Object>) -> Turn {
    let Some(kept) = memory else {
        let mut plain = Turn {
            request: turn.request.clone(),
            reply: turn.reply.clone(),
            ..Turn::default()
        };
        if turn.is_stopped {
            // Kept before the server noted what a stopped request did.
            plain.actions = UNRECORDED.to_owned();
            plain.outside = REMEMBERED.to_owned();
            plain.private = true;
            plain.unfinished = Some("stopped".to_owned());
        }
        return plain;
    };
    let mut told = saved(kept);
    told.request = without_added(&turn.request, &mut told);
    told.reply.clone_from(&turn.reply);
    let unfinished = kept.get("unfinished").and_then(Value::as_str);
    told.unfinished = match unfinished {
        Some("stopped" | "failed") => unfinished.map(str::to_owned),
        _ if turn.is_stopped => Some("stopped".to_owned()),
        _ => None,
    };
    let is_whole = told.work.len() == objects(kept.get("work")).count();
    let summary = kept.get("work_summary").and_then(Value::as_str);
    let through = kept.get("work_through").and_then(Value::as_u64);
    if let (true, Some(summary), Some(through @ 1..)) = (is_whole, summary, through) {
        told.work_summary = Some(summary.to_owned());
        told.work_through = Some(through);
    }
    told
}

/// The words of a request without what the user added while it ran. The chat shows both together, and
/// the work holds the added ones where the model read them. After an edit they are in the chat's
/// words alone.
fn without_added(shown: &str, turn: &mut Turn) -> String {
    let added = |message: &Value| -> Option<String> {
        let words = message["content"].as_str()?.strip_prefix(ADDED)?;
        let is_users = message["role"] == "user";
        words
            .strip_prefix(' ')
            .filter(|_| is_users)
            .map(str::to_owned)
    };
    let additions: Vec<String> = turn.work.iter().filter_map(added).collect();
    if additions.is_empty() {
        return shown.to_owned();
    }
    let whole = additions.iter().fold(turn.request.clone(), |whole, more| {
        format!("{whole}\n\n{more}")
    });
    if shown == whole {
        return std::mem::take(&mut turn.request);
    }
    turn.work.retain(|message| added(message).is_none());
    shown.to_owned()
}

/// A kept turn with its own fields alone. Its marks never say less than its work shows.
fn saved(kept: &Object) -> Turn {
    let text = |key| kept.get(key).map(said).unwrap_or_default();
    let channel = |key| Some(text(key)).filter(|it| CHANNELS.contains(&it.as_str()));
    let work = work(kept.get("work"));
    let seen = wrapped_origins(&work);
    let mut outside = kept.get("outside").map(origin_name).unwrap_or_default();
    if outside.is_empty() || outside == LISTING {
        if let Some(other) = seen.iter().find(|origin| *origin != LISTING) {
            outside.clone_from(other);
        } else if !seen.is_empty() {
            LISTING.clone_into(&mut outside);
        }
    }
    let when = kept.get("when").and_then(Value::as_f64);
    Turn {
        request: text("request"),
        reply: text("reply"),
        actions: text("actions"),
        outside,
        private: is_true(kept, "private")
            || seen.iter().any(|origin| PRIVATE.contains(&origin.as_str())),
        looked: text("looked"),
        work,
        said: channel("said").unwrap_or_default(),
        answered: channel("answered").unwrap_or_default(),
        when: when.filter(|at| *at > 0. && *at < LATEST).unwrap_or(0.),
        thought: first(&text("thought"), LONGEST_THOUGHT).to_owned(),
        uid: Some(text("uid"))
            .filter(|uid| is_uid(uid))
            .unwrap_or_default(),
        ..Turn::default()
    }
}

fn is_uid(uid: &str) -> bool {
    let is_digit = |digit: u8| digit.is_ascii_digit() || (b'a'..=b'f').contains(&digit);
    uid.len() == 16 && uid.bytes().all(is_digit)
}

/// The calls and results of a kept turn, with nothing that a message lacks: a kept turn cannot add
/// a system message or a field that the model's server would act on.
fn work(kept: Option<&Value>) -> Vec<Value> {
    let messages = objects(kept).filter_map(|message| {
        let role = message.get("role")?.as_str()?;
        let content = message.get("content")?.as_str()?;
        let mut told = json!({"role": role, "content": content});
        match role {
            "user" => {}
            "tool" => {
                let call = message.get("tool_call_id").map(said);
                told["tool_call_id"] = call.unwrap_or_default().into();
            }
            "assistant" => {
                let calls: Vec<Value> = objects(message.get("tool_calls")).map(call).collect();
                if !calls.is_empty() {
                    told["tool_calls"] = calls.into();
                }
            }
            _ => return None,
        }
        Some(told)
    });
    answered(messages.collect())
}

fn call(call: &Object) -> Value {
    let text = |value: Option<&Value>| value.map(said).unwrap_or_default();
    let function = |key| text(call.get("function").and_then(|function| function.get(key)));
    json!({
        "id": text(call.get("id")),
        "type": "function",
        "function": {"name": function("name"), "arguments": function("arguments")},
    })
}

/// The messages up to the last call whose results all came back. A model's server may refuse a call
/// without its result, or a result without its call.
fn answered(mut messages: Vec<Value>) -> Vec<Value> {
    let mut end = 0;
    let mut waiting: HashSet<String> = HashSet::new();
    for (at, message) in messages.iter().enumerate() {
        if let Some(calls) = message["tool_calls"].as_array() {
            waiting = calls.iter().map(|call| said(&call["id"])).collect();
        } else if message["role"] == "tool" && !waiting.remove(&said(&message["tool_call_id"])) {
            break;
        }
        if waiting.is_empty() {
            end = at + 1;
        }
    }
    messages.truncate(end);
    messages
}

/// Where the results in the work came from that are wrapped as outside data, the first seen first.
fn wrapped_origins(work: &[Value]) -> Vec<String> {
    let mut origins: Vec<String> = Vec::new();
    for result in work.iter().filter(|message| message["role"] == "tool") {
        let text = result["content"].as_str().unwrap_or_default();
        for after in text.split("<data origin=\"").skip(1) {
            let Some((origin, _)) = after.split_once("\">") else {
                continue;
            };
            if is_origin(origin) && !origins.iter().any(|seen| seen == origin) {
                origins.push(origin.to_owned());
            }
        }
    }
    origins
}

fn is_origin(name: &str) -> bool {
    let is_part = |letter: u8| letter.is_ascii_lowercase() || letter == b'_';
    (1..=32).contains(&name.len()) && name.bytes().all(is_part)
}

/// The mark a kept turn has, or `outside` for one that is no plain name.
pub fn origin_name(value: &Value) -> String {
    match value.as_str() {
        Some(name) if name.is_empty() || is_origin(name) => name.to_owned(),
        _ => "outside".to_owned(),
    }
}

/// Where the text of a turn came from, never less than is known here: `seen` holds the origins of what
/// the request read, `is_private` that some of it is the user's own.
pub fn outside(told: Option<&Object>, seen: &BTreeSet<String>, is_private: bool) -> Object {
    let is_here = |origin: &&String| ON_THE_PC.contains(&origin.as_str());
    let is_kept = |origin: &&String| {
        [
            REMEMBERED,
            REMEMBERED_LISTING,
            REMEMBERED_OWN,
            REMEMBERED_PRIVATE,
        ]
        .contains(&origin.as_str())
    };
    let there = seen.iter().find(|it| !is_here(it) && !is_kept(it));
    let here = seen.iter().find(is_here);
    let said = told.and_then(|told| told.get("outside"));
    let mut outside = said.map_or_else(String::new, origin_name);
    if let Some(there) = there
        && (outside.is_empty() || ON_THE_PC.contains(&&*outside))
    {
        outside.clone_from(there);
    } else if let Some(here) = here
        && (outside.is_empty() || outside == LISTING)
    {
        outside.clone_from(here);
    } else if outside.is_empty() && !seen.is_empty() {
        let is_listing = seen.len() == 1 && seen.contains(REMEMBERED_LISTING);
        outside = if is_listing { LISTING } else { REMEMBERED }.to_owned();
    }
    let is_private = is_private
        || seen.contains(REMEMBERED_PRIVATE)
        || told.is_some_and(|told| is_true(told, "private"));
    let is_private = is_private && !outside.is_empty();
    Object::from_iter([
        ("outside".to_owned(), outside.into()),
        ("private".to_owned(), is_private.into()),
    ])
}

/// The bytes of `object` as Python writes it, which puts a space after each comma and colon.
fn size(object: &Object) -> usize {
    struct Count(usize);
    impl io::Write for Count {
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            self.0 += bytes.len();
            Ok(bytes.len())
        }
        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }
    fn spaces(value: &Value) -> usize {
        match value {
            Value::Object(object) => spaces_of(object),
            Value::Array(items) => {
                items.len().saturating_sub(1) + items.iter().map(spaces).sum::<usize>()
            }
            _ => 0,
        }
    }
    fn spaces_of(object: &Object) -> usize {
        (2 * object.len()).saturating_sub(1) + object.values().map(spaces).sum::<usize>()
    }
    let mut count = Count(0);
    match serde_json::to_writer(&mut count, object) {
        Ok(()) => count.0 + spaces_of(object),
        Err(_) => usize::MAX, // What cannot be written is not kept.
    }
}

/// A text, or what stands in the place of one.
fn said(value: &Value) -> String {
    value
        .as_str()
        .map_or_else(|| value.to_string(), str::to_owned)
}

fn first(text: &str, most: usize) -> &str {
    let end = text.char_indices().nth(most).map_or(text.len(), |it| it.0);
    &text[..end]
}

fn strip(text: &str) -> &str {
    text.trim_matches(is_space)
}

fn list(value: Option<&Value>) -> &[Value] {
    value
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or_default()
}

fn objects(value: Option<&Value>) -> impl Iterator<Item = &Object> {
    list(value).iter().filter_map(Value::as_object)
}

fn is_true(object: &Object, key: &str) -> bool {
    object.get(key) == Some(&Value::Bool(true))
}

/// Whether Python takes the value for something.
fn is_something(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(is) => *is,
        Value::Number(number) => number.as_f64() != Some(0.),
        Value::String(text) => !text.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(object) => !object.is_empty(),
    }
}

#[cfg(test)]
mod tests {
    use anyhow::Context as _;

    use super::*;

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");

    /// The cases of one part. `<long>` in one stands for as many letters as its `long` says.
    fn cases(part: &str) -> anyhow::Result<Vec<Value>> {
        let cases = serde_json::from_str::<Value>(CASES)?[part].take();
        let cases = cases.as_array().context("no cases")?;
        let long = |case: &Value| {
            let most = usize::try_from(case["long"].as_u64().unwrap_or(0))?;
            let text = case.to_string().replace("<long>", &"x".repeat(most));
            Ok(serde_json::from_str(&text)?)
        };
        cases.iter().map(long).collect()
    }

    fn exchange(turn: &Value) -> anyhow::Result<Exchange> {
        Ok(Exchange {
            request: turn["request"].as_str().context("no request")?.to_owned(),
            reply: turn["reply"].as_str().context("no reply")?.to_owned(),
            is_stopped: turn["stopped"] == true,
            memory: turn["memory"].as_object().cloned(),
        })
    }

    fn told(what: Option<Object>) -> Value {
        what.map_or(Value::Null, Value::Object)
    }

    #[test]
    fn a_kept_chat_is_read_as_python_reads_it() -> anyhow::Result<()> {
        for case in cases("chats")? {
            let turns = case["turns"].as_array().context("no turns")?;
            let turns = turns.iter().map(exchange).collect::<Result<Vec<_>, _>>()?;
            let data = data(&turns, Some(&case["summary"]), &Object::new())?;
            assert_eq!(json!(marks(&data)), case["marks"], "{}", case["name"]);
            assert_eq!(Value::Object(data), case["data"], "{}", case["name"]);
        }
        Ok(())
    }

    #[test]
    fn a_turn_is_kept_as_python_keeps_it() -> anyhow::Result<()> {
        for case in cases("kept_turns")? {
            assert_eq!(
                told(kept_turn(&case["turn"])),
                case["kept"],
                "{}",
                case["name"]
            );
        }
        Ok(())
    }

    #[test]
    fn a_summary_is_kept_as_python_keeps_it() -> anyhow::Result<()> {
        for case in cases("kept_summaries")? {
            let sent = case["sent"].as_object().context("nothing sent")?;
            let kept = kept_summary(&case["chat"], sent);
            assert_eq!(told(kept), case["kept"], "{}", case["name"]);
        }
        for case in cases("summaries")? {
            assert_eq!(
                told(clean_summary(&case["raw"])),
                case["clean"],
                "{}",
                case["name"]
            );
        }
        Ok(())
    }

    fn worked(long: usize, through: u64) -> Object {
        let said = |text: String| json!({"role": "assistant", "content": text});
        let work = [said("old".repeat(long)), said("new".to_owned())];
        let turn = json!({
            "request": "Go on", "reply": "Done.", "actions": "Edit file", "outside": "file",
            "work": work, "work_summary": "Two pages are written.", "work_through": through,
        });
        turn.as_object().cloned().unwrap()
    }

    #[test]
    fn a_turn_that_is_too_long_keeps_the_summary_of_its_work() {
        let whole = worked(10, 1);
        assert_eq!(kept_turn(&whole.clone().into()), Some(whole));
        // What the summary covers goes first.
        let lean = kept_turn(&worked(MOST_KEPT, 1).into()).unwrap();
        assert_eq!(lean["work"][1]["content"], "new");
        assert_eq!(
            (&lean["work_summary"], &lean["work_through"]),
            (&json!("Two pages are written."), &json!(1))
        );
        // Then all of the work, where the newest of it is too long by itself.
        let mut turn = worked(1, 1);
        turn["work"][1]["content"] = "new".repeat(MOST_KEPT).into();
        let least = kept_turn(&turn.clone().into()).unwrap();
        assert_eq!(least["work"].as_array().unwrap().len(), 1);
        assert_eq!(least["work_summary"], "Two pages are written.");
        // The engine reads both with the summary.
        for kept in [lean, least] {
            let turn = Exchange {
                request: "Go on".to_owned(),
                reply: "Done.".to_owned(),
                is_stopped: false,
                memory: Some(kept),
            };
            let sent = data(&[turn], None, &Object::new()).unwrap();
            assert_eq!(sent["turns"][0]["work_summary"], "Two pages are written.");
            assert_eq!(sent["turns"][0]["work_through"], 1);
        }
        // Work that nothing sums up can only go as a whole.
        let plain = kept_turn(&worked(MOST_KEPT, 0).into()).unwrap();
        assert!(!plain.contains_key("work") && !plain.contains_key("work_summary"));
        assert_eq!(plain["reply"], "Done.");
    }

    #[test]
    fn older_turns_give_way_with_the_work_that_their_summary_covers() {
        let turn = |memory: Object| Exchange {
            request: "Go on".to_owned(),
            reply: "Done.".to_owned(),
            is_stopped: false,
            memory: Some(memory),
        };
        let most = MOST_KEPT / 3 - 1000;
        let turns: Vec<_> = (0..8).map(|_| turn(worked(most, 1))).collect();
        let sent = sent(&turns);
        let length = |at: usize| size(sent[at].as_ref().unwrap());
        assert!(length(7) > most && length(3) > most);
        assert!(length(0) < 1000);
        for memory in &sent {
            let memory = memory.as_ref().unwrap();
            assert_eq!(memory["work_summary"], "Two pages are written.");
        }
        assert!(sent.iter().flatten().map(size).sum::<usize>() <= MOST_SENT);
    }

    #[test]
    fn what_is_known_of_a_chat_is_read_within_its_limits() {
        let tried = "a".repeat(64);
        let paths: Vec<_> = (0..60).map(|n| format!("{n}.md")).collect();
        let raw = json!({
            "touched": paths, "groups": ["preview", "", 3], "token_ratio": 1.5, "tried": tried, "more": 1,
        });
        let known = clean_known(&raw);
        assert_eq!(known["touched"].as_array().unwrap().len(), MOST_TOUCHED);
        assert_eq!(known["groups"], json!(["preview"]));
        assert_eq!(
            (&known["token_ratio"], &known["tried"]),
            (&json!(1.5), &json!(tried))
        );
        assert!(!known.contains_key("more"));
        let odd = json!({"touched": "a.md", "groups": null, "token_ratio": "1", "tried": "../x"});
        for raw in [odd, json!(null), json!([1])] {
            assert_eq!(clean_known(&raw), Object::new(), "{raw}");
        }
    }

    #[test]
    fn a_turn_whose_time_is_none_cannot_be_read_again() {
        let turn = |at: Value| {
            json!({"request": "a", "at": at})
                .as_object()
                .cloned()
                .unwrap()
        };
        assert!(is_readable(&turn(json!(1.5))));
        assert!(is_readable(
            &json!({"request": "a"}).as_object().cloned().unwrap()
        ));
        for at in [json!("x"), json!(null), json!([1])] {
            assert!(!is_readable(&turn(at)));
        }
    }
}
