//! What a chat holds and how the model reads it again. Where it is kept is the client's part.
use crate::inert;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::path::Path;
use uuid::Uuid;

pub fn message_chars(items: &[Value]) -> usize {
    items
        .iter()
        .map(|v| {
            let text = if let Some(parts) = v["content"].as_array() {
                parts
                    .iter()
                    .map(|part| match part["type"].as_str() {
                        Some("image_url") => 3 * 1024, // vision tokens, independent of transport encoding
                        _ => part["text"].as_str().map_or(0, |s| s.chars().count()),
                    })
                    .sum()
            } else {
                v["content"].as_str().map_or(0, |s| s.chars().count())
            };
            let calls = v
                .get("tool_calls")
                .map_or(0, |c| c.to_string().chars().count());
            let thought = v["reasoning_content"]
                .as_str()
                .map_or(0, |s| s.chars().count());
            (text + thought + calls).div_ceil(3) * 3 + 24
        })
        .sum()
}

fn escaped_prefix(mut text: &str, room: usize) -> String {
    take_escaped(&mut text, room)
}

pub fn take_escaped(text: &mut &str, mut room: usize) -> String {
    let mut end = 0;
    for ch in text.chars() {
        let size = if matches!(ch, '<' | '>') { 4 } else { 1 };
        if room < size {
            break;
        }
        room -= size;
        end += ch.len_utf8();
    }
    let (prefix, rest) = text.split_at(end);
    *text = rest;
    inert(prefix)
}

pub fn digest(input: &str) -> String {
    format!("{:x}", Sha256::digest(input.as_bytes()))
}
/// Seconds since 1970, as a chat saves them.
pub fn now() -> f64 {
    jiff::Timestamp::now().as_millisecond() as f64 / 1000.
}
pub fn id() -> String {
    Uuid::new_v4().simple().to_string()
}
/// A task list as the model reads it.
pub fn task_lines(entries: &[Value]) -> Vec<String> {
    entries
        .iter()
        .filter_map(|row| {
            let content = row["content"].as_str()?;
            let content = content.split_whitespace().collect::<Vec<_>>().join(" ");
            if content.is_empty() {
                return None;
            }
            let mark = match row["status"].as_str() {
                Some("completed") => "x",
                Some("in_progress") => ">",
                _ => " ",
            };
            Some(format!("- [{mark}] {content}"))
        })
        .collect()
}

/// Written files named beside a summary. A short list let the model invent the rest.
pub const MAX_FILES: usize = 40;

pub struct Conversation {
    pub sid: String,
    pub meta: Value,
    pub data: Value,
}

/// Whether a value that comes back from elsewhere has the type this field of a chat must have.
pub fn chat_field(key: &str, value: &Value) -> bool {
    match key {
        "summary" | "title" | "auto_title" => value.is_string(),
        "summary_outside" | "summary_private" => value.is_boolean(),
        "summary_upto" => value.is_u64(),
        "compact_meta" => value.is_object(),
        "token_ratio" => value.is_number(),
        _ => false,
    }
}

impl Conversation {
    pub fn new(folder: &Path, effort: &str, now: f64) -> Self {
        let sid = id()[..12].to_owned();
        let data = json!({"version":1,"summary":"","summary_outside":false,"summary_private":false,"summary_upto":0,"plan":[],"touched":[],"saved_at":0.0,"revision":"","turns":[],"views":{},"budgets":{},"session":"","era":""});
        let meta = json!({"session_id":sid,"cwd":folder,"updated_at":now,"effort":effort,"preview":"","title":"","timings":{},"turns":0,"context_tokens":0});
        Self { sid, meta, data }
    }
    pub fn turns(&self) -> &[Value] {
        self.data["turns"].as_array().map_or(&[], Vec::as_slice)
    }
    pub fn summary_upto(&self) -> usize {
        self.data["summary_upto"]
            .as_u64()
            .map_or(0, |n| (n as usize).min(self.turns().len()))
    }
    pub fn active_turns(&self) -> &[Value] {
        &self.turns()[self.summary_upto()..]
    }
    pub fn set_plan(&mut self, entries: Vec<Value>) {
        self.data["plan"] = json!(entries);
    }
    pub fn record_touched(&mut self, paths: &[String]) {
        if paths.is_empty() {
            return;
        }
        let mut list: Vec<String> = self.data["touched"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|v| v.as_str().map(str::to_owned))
            .collect();
        for path in paths {
            if path.is_empty() {
                continue;
            }
            list.retain(|existing| existing != path);
            list.push(path.clone());
        }
        if list.len() > 50 {
            list.drain(..list.len() - 50);
        }
        self.data["touched"] = json!(list);
    }
    pub fn rehydration_note(&self) -> String {
        let mut sections = Vec::new();
        if let Some(entries) = self.data["plan"]
            .as_array()
            .filter(|rows| rows.iter().any(|row| row["status"] != "completed"))
        {
            let lines = task_lines(entries);
            if !lines.is_empty() {
                sections.push(format!(
                    "Task list an earlier request left open (only the user can ask to resume it):\n{}",
                    lines.join("\n")
                ));
            }
        }
        if let Some(paths) = self.data["touched"].as_array().filter(|v| !v.is_empty()) {
            let names: Vec<&str> = paths
                .iter()
                .filter_map(|v| v.as_str().filter(|s| !s.is_empty()))
                .collect();
            if !names.is_empty() {
                sections.push(format!(
                    "Files written in this chat: {}",
                    names[names.len().saturating_sub(MAX_FILES)..].join(", ")
                ));
            }
        }
        sections.join("\n\n")
    }
    pub fn token_estimate(&self) -> usize {
        message_chars(&self.messages(usize::MAX)).div_ceil(3)
    }
    pub fn messages(&self, limit: usize) -> Vec<Value> {
        let mut chosen = Vec::new();
        let mut messages = Vec::new();
        let active = self.active_turns();
        if let Some(summary) = self.data["summary"].as_str().filter(|s| !s.is_empty()) {
            let room = if active.is_empty() { limit } else { limit / 3 };
            if room > 160 {
                let state = self.rehydration_note();
                let combined = if state.is_empty() {
                    summary.to_owned()
                } else {
                    format!("{summary}\n\n{state}")
                };
                let text = escaped_prefix(&combined, room - 160);
                messages.push(json!({"role":"user","content":format!("Previous conversation summary:\n<data origin=\"memory\">{text}</data>")}));
                messages.push(json!({"role":"assistant","content":"Understood."}));
            }
        }
        let mut used = message_chars(&messages);
        for t in active.iter().rev() {
            let full = t["request"].as_str().unwrap_or("");
            let mut prompt = full;
            let raw = t["work"].as_array().map(Vec::as_slice).unwrap_or_default();
            let covered = t["work_through"].as_u64().unwrap_or(0) as usize;
            let summary = t["work_summary"]
                .as_str()
                .filter(|s| !s.is_empty() && covered > 0 && covered <= raw.len());
            let work = if summary.is_some() {
                &raw[covered..]
            } else {
                raw
            };
            for user in work.iter().rev().filter(|v| v["role"] == "user") {
                if let Some(rest) = user["content"]
                    .as_str()
                    .and_then(|s| prompt.strip_suffix(s))
                    .and_then(|s| s.strip_suffix('\n'))
                {
                    prompt = rest;
                }
            }
            let mut items = vec![json!({"role":"user","content":prompt})];
            if let Some(note) = summary {
                let safe = inert(note);
                items[0]["content"] = json!(format!(
                    "{prompt}\nPrevious work:\n<data origin=\"memory\">{safe}</data>"
                ));
            }
            for v in work {
                if matches!(v["role"].as_str(), Some("assistant" | "tool" | "user"))
                    && v["content"].is_string()
                {
                    let mut item = json!({"role":v["role"],"content":v["content"]});
                    if v["role"] == "tool" {
                        item["tool_call_id"] = v["tool_call_id"].clone();
                    } else if v["tool_calls"].is_array() {
                        item["tool_calls"] = v["tool_calls"].clone();
                    }
                    if item["role"] == "user" && items.last().is_some_and(|v| v["role"] == "user") {
                        let prev = items.last_mut().unwrap();
                        prev["content"] = json!(format!(
                            "{}\n{}",
                            prev["content"].as_str().unwrap_or_default(),
                            item["content"].as_str().unwrap_or_default()
                        ));
                    } else {
                        items.push(item);
                    }
                }
            }
            let done = t["actions"]
                .as_str()
                .filter(|v| !v.is_empty())
                .unwrap_or("none (nothing was changed)");
            let mut reply = t["reply"].as_str().unwrap_or_default().to_owned();
            if let Some(looked) = t["looked"].as_str().filter(|v| !v.is_empty()) {
                reply = format!("[looked up: {looked}] {reply}");
            }
            if let Some(origin) = t["outside"].as_str().filter(|v| !v.is_empty()) {
                let safe = if origin.bytes().all(|b| b.is_ascii_lowercase() || b == b'_') {
                    origin
                } else {
                    "outside"
                };
                reply = format!("<data origin=\"{safe}\">{}</data>", inert(&reply));
            }
            // Jarvis's own words on how it ended stay outside the data the turn may have read.
            match t["unfinished"].as_str() {
                Some("stopped") => {
                    let stopped = "(The user stopped this request before it finished.)";
                    // Of an answer said aloud, the start was heard.
                    reply = if t["spoken"] == true {
                        format!("{reply} {stopped}")
                    } else {
                        stopped.into()
                    }
                }
                Some(_) => reply = "(This request failed before it finished.)".into(),
                None => {}
            }
            let answered = match t["answered"].as_str() {
                Some("chat") => "(answered in the chat) ",
                Some("voice") => "(answered aloud) ",
                _ => "",
            };
            let mut last = json!({"role":"assistant","content":format!("[actions taken: {done}] {answered}{reply}")});
            if let Some(thought) = t["thought"].as_str().filter(|s| !s.is_empty()) {
                last["reasoning_content"] = json!(thought);
            }
            items.push(last);
            let room = limit.saturating_sub(used);
            if message_chars(&items) > room {
                let last = items.pop().unwrap();
                items.truncate(1);
                items[0]["content"] = json!(full);
                items.push(last);
            }
            if message_chars(&items) > room && chosen.is_empty() && room >= 150 {
                let share = (room - 48) / 6 * 3;
                items[0]["content"] = json!(full.chars().take(share).collect::<String>());
                let text = t["reply"].as_str().unwrap_or_default();
                let excerpt = escaped_prefix(text, share - 32);
                items[1]["content"] = json!(format!("<data origin=\"memory\">{excerpt}</data>"));
            }
            let cost = message_chars(&items);
            if cost > room {
                break;
            }
            used += cost;
            chosen.push(items);
        }
        messages.extend(chosen.into_iter().rev().flatten());
        messages
    }
    #[allow(clippy::too_many_arguments)]
    pub fn append(
        &mut self,
        prompt: &str,
        reply: &str,
        work: Vec<Value>,
        source: &str,
        actions: &str,
        when: f64,
    ) {
        let turn = json!({"request":prompt,"reply":reply,"actions":actions,"outside":source,"at":0.0,"when":when,"uid":id()[..16].to_string(),"private":!work.is_empty(),"looked":"","said":"","answered":"","work":work});
        self.data["turns"]
            .as_array_mut()
            .expect("checked conversation")
            .push(turn);
    }
}
