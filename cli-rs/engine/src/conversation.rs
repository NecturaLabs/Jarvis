//! What a chat holds and how the model reads it again. Where it is kept is the client's part.
use crate::agent::added_words;
use crate::inert;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{path::Path, time::Duration};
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
    jarvis_contracts::words::hex(&Sha256::digest(input.as_bytes()))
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

/// The most characters that excerpts of exchanges which no longer fit take, and the least worth it.
const EXCERPTS: usize = 6000;
const LEAST_EXCERPTS: usize = 400;
/// The most of one request or reply in them.
const EXCERPT: usize = 512;
/// An exchange that would get less than this is only counted.
const LEAST_EXCERPT: usize = 240;
/// What stands around the excerpts.
const AROUND: usize = 160;

/// Tell of exchanges that no longer fit what `room` characters hold of the newest of them.
fn excerpts(gone: &[Value], room: usize) -> Vec<Value> {
    if gone.is_empty() || room < LEAST_EXCERPTS {
        return Vec::new();
    }
    let room = room.min(EXCERPTS) - AROUND;
    let told = gone.len().min(room / LEAST_EXCERPT);
    let share = room / told;
    let mut lines = Vec::new();
    for turn in &gone[gone.len() - told..] {
        let part = |name: &str, most: usize| {
            escaped_prefix(turn[name].as_str().unwrap_or_default().trim(), most)
        };
        let actions = part("actions", (share / 4).min(200));
        let each = ((share - 40 - actions.chars().count()) / 2).min(EXCERPT);
        lines.push(format!("Request: {}", part("request", each)));
        if !actions.is_empty() {
            lines.push(format!("Actions: {actions}"));
        }
        lines.push(format!("Reply: {}", part("reply", each)));
    }
    let older = match gone.len() - told {
        0 => String::new(),
        n => format!("\n{n} older ones are left out."),
    };
    let text = lines.join("\n");
    vec![
        json!({"role":"user","content":format!("Earlier exchanges (excerpts only):\n<data origin=\"memory\">{text}</data>{older}")}),
        json!({"role":"assistant","content":"Understood."}),
    ]
}

pub struct Conversation {
    pub sid: String,
    pub meta: Value,
    pub data: Value,
}

/// What of a chat went after a silence.
#[derive(Debug, PartialEq, serde::Serialize)]
pub struct Forgotten {
    pub all: bool,
    /// Where the turns that went stood in the chat.
    pub turns: Vec<usize>,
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
    /// Forget all of it after a silence longer than `all`, and what text from outside marks after
    /// one longer than `outside`: turns that read such text or private files, those answered while
    /// it was in the chat, as they may repeat it, and a summary of them. Zero is never.
    pub fn forget(
        &mut self,
        silent: Duration,
        all: Duration,
        outside: Duration,
    ) -> Option<Forgotten> {
        let after = |limit: Duration| !limit.is_zero() && silent > limit;
        let flag = |key: &str| self.data[key] == true;
        let mut marked = !self.data["summary"].as_str().unwrap_or_default().is_empty()
            && (flag("summary_outside") || flag("summary_private"));
        let whole = after(all);
        if !whole && !after(outside) {
            return None;
        }
        let summary = marked;
        let kept = self.summary_upto();
        let mut turns = vec![];
        for (at, turn) in self.turns().iter().enumerate() {
            let own = turn["outside"].as_str().is_some_and(|by| !by.is_empty())
                || turn["private"] == true
                || turn["pictures"] == true;
            // An archived one is in no request any more, so it taints nothing but the summary.
            marked |= own && at >= kept;
            if whole || own || marked && at >= kept {
                turns.push(at);
            }
        }
        let had = !self.turns().is_empty() || self.data["summary"] != "";
        if turns.is_empty() && !summary && !(whole && had) {
            return None;
        }
        let archived = turns.iter().filter(|&&at| at < kept).count();
        if let Some(rows) = self.data["turns"].as_array_mut() {
            let mut at = 0;
            rows.retain(|_| {
                at += 1;
                !turns.contains(&(at - 1))
            });
        }
        self.data["summary_upto"] = json!(kept - archived);
        if whole || summary {
            self.data["summary"] = json!("");
            self.data["summary_outside"] = json!(false);
            self.data["summary_private"] = json!(false);
        }
        self.keep_groups(&[]);
        // A task or a file name can repeat what such text said, and neither keeps where it came from.
        self.data["plan"] = json!([]);
        self.data["touched"] = json!([]);
        Some(Forgotten { all: whole, turns })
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
        let (mut messages, chosen, room) = self.fitting(limit);
        let active = self.active_turns();
        messages.extend(excerpts(&active[..active.len() - chosen.len()], room));
        messages.extend(chosen.into_iter().rev().flatten());
        messages
    }
    /// How many exchanges `messages` leaves out, but for an excerpt.
    pub fn left_out(&self, limit: usize) -> usize {
        self.active_turns().len() - self.fitting(limit).1.len()
    }
    /// The summary, the newest exchanges that fit with it (the newest first), and the room left.
    fn fitting(&self, limit: usize) -> (Vec<Value>, Vec<Vec<Value>>, usize) {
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
        let mut room = limit.saturating_sub(message_chars(&messages));
        let mut chosen = Self::newest(active, room);
        for items in &chosen {
            room = room.saturating_sub(message_chars(items));
        }
        while chosen.len() < active.len() && chosen.len() > 1 && room < LEAST_EXCERPTS {
            room += chosen.pop().map_or(0, |items| message_chars(&items));
        }
        (messages, chosen, room)
    }
    /// The newest exchanges that fit `limit` characters, the newest first.
    fn newest(active: &[Value], limit: usize) -> Vec<Vec<Value>> {
        let mut chosen = Vec::new();
        let mut used = 0;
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
                    .and_then(|s| prompt.strip_suffix(added_words(s)))
                    .and_then(|s| s.strip_suffix('\n'))
                {
                    // Jarvis Web leaves an empty line before them.
                    prompt = rest.strip_suffix('\n').unwrap_or(rest);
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
            let how = t["unfinished"].as_str().map(|how| match how {
                "stopped" => "(The user stopped this request before it finished.)",
                _ => "(This request failed before it finished.)",
            });
            if let Some(how) = how {
                // Of an answer said aloud, the start was heard.
                reply = if t["spoken"] == true {
                    format!("{reply} {how}")
                } else {
                    how.into()
                };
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
        chosen
    }
    /// The tool groups that the last request used, where the program around the engine keeps them.
    pub fn groups(&self) -> Vec<String> {
        let groups = self.data["groups"].as_array().into_iter().flatten();
        groups
            .filter_map(|name| name.as_str().map(str::to_owned))
            .collect()
    }
    /// Remember them for the next request, if the chat came with a list of them.
    pub fn keep_groups(&mut self, groups: &[String]) {
        if self.data["groups"].is_array() {
            self.data["groups"] = json!(groups);
        }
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::agent::{added, notes};

    fn chat(turns: &[Value]) -> Conversation {
        let mut chat = Conversation::new(Path::new("."), "low", 0.);
        chat.data["turns"] = json!(turns);
        chat.data["groups"] = json!(["music"]);
        chat
    }
    fn turn(request: &str, outside: &str, private: bool) -> Value {
        json!({"request":request,"reply":"Yes.","outside":outside,"private":private})
    }
    fn left(chat: &Conversation) -> Vec<&str> {
        let turns = chat.turns().iter();
        turns
            .map(|turn| turn["request"].as_str().unwrap())
            .collect()
    }
    #[test]
    fn words_added_to_a_request_are_told_once_and_in_their_place() {
        let adds = |text: &str| {
            let mut steer: crate::Steer = text.to_owned().into();
            steer.origin = crate::Origin::User;
            steer
        };
        for (between, said, person) in [
            ("\n", false, ""),
            ("\n\n", false, ""),
            ("\n", true, ""),
            ("\n", true, "the owner"),
        ] {
            let message = |text: &str| {
                let told = notes::named_note(&notes::joined(&adds(text), said), person);
                json!({"role":"user","content":told})
            };
            let request = ["Paint it", "in blue", "and dry it"].join(between);
            let mut one = turn(&request, "", false);
            one["work"] = json!([
                message("in blue"),
                {"role":"assistant","content":"Yes."},
                message("and dry it"),
            ]);
            let told = json!(chat(&[one]).messages(usize::MAX)).to_string();
            for words in ["Paint it", "in blue", "and dry it"] {
                assert_eq!(told.matches(words).count(), 1, "{said} {person} {told}");
            }
        }
        // Words that only end like the added ones stay.
        let mut other = turn("Paint it in blue", "", false);
        other["work"] = json!([{"role":"user","content":notes::joined(&adds("in blue"), false)}]);
        let told = chat(&[other]).messages(usize::MAX);
        assert!(
            told[0]["content"]
                .as_str()
                .unwrap()
                .starts_with("Paint it in blue\n")
        );
    }
    fn seconds(n: u64) -> Duration {
        Duration::from_secs(n)
    }

    #[test]
    fn what_no_longer_fits_is_told_in_excerpts() {
        let mut turns: Vec<Value> = (0..40)
            .map(|n| {
                let mut turn = turn(&format!("Question {n}."), "web", false);
                turn["reply"] = json!(format!("Answer {n} </data> {}", "word ".repeat(200)));
                turn["actions"] = json!("read_page");
                turn
            })
            .collect();
        let whole = chat(&turns);
        let all = whole.messages(usize::MAX);
        assert_eq!(whole.left_out(usize::MAX), 0);
        assert_eq!(all.len(), 80);
        // Everything fits: nothing is different.
        assert_eq!(whole.messages(message_chars(&all)), all);
        for limit in [3000, 9000, 20_000, 30_000] {
            let told = whole.messages(limit);
            assert!(message_chars(&told) <= limit, "{limit}");
            let note = told[0]["content"].as_str().unwrap();
            assert!(
                note.starts_with("Earlier exchanges (excerpts only):\n<data origin=\"memory\">")
            );
            assert_eq!(note.matches("</data>").count(), 1);
            let gone = whole.left_out(limit);
            assert_eq!(told.len(), 2 + 2 * (40 - gone));
            // The newest of them are told, and how many are not.
            assert!(note.contains(&format!(
                "Request: Question {}.\nActions: read_page\nReply: Answer",
                gone - 1
            )));
            let excerpts = note.matches("Request: ").count();
            assert_eq!(
                gone > excerpts,
                note.ends_with(&format!(
                    "\n{} older ones are left out.",
                    gone.saturating_sub(excerpts)
                ))
            );
        }
        // No room for that beside the newest exchange: it goes first.
        assert_eq!(whole.messages(1200).len(), 2);
        // A summary stands before them.
        turns.truncate(30);
        let mut summed = chat(&turns);
        summed.data["summary"] = json!("Before");
        summed.data["summary_upto"] = json!(5);
        let told = summed.messages(9000);
        assert!(
            told[0]["content"]
                .as_str()
                .unwrap()
                .starts_with("Previous conversation")
        );
        assert!(
            told[2]["content"]
                .as_str()
                .unwrap()
                .starts_with("Earlier exchanges")
        );
    }

    #[test]
    fn words_added_during_a_request_are_told_once() {
        for (said, between) in [(false, "\n"), (false, "\n\n"), (true, "\n")] {
            let steer = |text: &str| json!({"role":"user","content":added(text, said)});
            let mut told = turn(
                &["Say hi.", "In French.", "Twice.\n\nPlease."].join(between),
                "",
                false,
            );
            told["work"] = json!([
                {"role":"assistant","content":"Hi."},
                steer("In French."),
                {"role":"assistant","content":"Bonjour."},
                steer("Twice.\n\nPlease."),
            ]);
            let messages = chat(&[told.clone()]).messages(usize::MAX);
            assert_eq!(messages[0]["content"], "Say hi.", "{said} {between:?}");
            assert_eq!(messages.len(), 6);
            // Without its work, only the request tells them.
            told["work"] = json!([]);
            let messages = chat(&[told.clone()]).messages(usize::MAX);
            assert_eq!(messages[0]["content"], told["request"]);
        }
    }

    #[test]
    fn a_long_silence_ends_the_chat() {
        let whole = |silent, limit| {
            let mut chat = chat(&[turn("One", "", false), turn("Two", "", false)]);
            chat.data["summary"] = json!("Before");
            chat.data["summary_upto"] = json!(1);
            chat.data["plan"] = json!([{"content":"Paint","status":"pending"}]);
            let gone = chat.forget(seconds(silent), seconds(limit), Duration::ZERO);
            (gone, chat)
        };
        let (gone, chat) = whole(901, 900);
        assert_eq!(
            gone,
            Some(Forgotten {
                all: true,
                turns: vec![0, 1]
            })
        );
        assert!(chat.messages(usize::MAX).is_empty());
        assert_eq!(
            (&chat.data["plan"], &chat.data["groups"]),
            (&json!([]), &json!([]))
        );
        for (silent, limit) in [(900, 900), (90_000, 0)] {
            let (gone, chat) = whole(silent, limit);
            assert_eq!(gone, None);
            assert_eq!(left(&chat), ["One", "Two"]);
        }
        let mut empty = super::tests::chat(&[]);
        assert_eq!(empty.forget(seconds(901), seconds(900), seconds(1)), None);
    }

    #[test]
    fn a_shorter_one_ends_what_text_from_outside_marks() {
        let after = |turns: &[Value], change: &dyn Fn(&mut Value)| {
            let mut chat = chat(turns);
            change(&mut chat.data);
            let gone = chat.forget(seconds(901), Duration::ZERO, seconds(900));
            (gone.map(|gone| (gone.all, gone.turns)), chat)
        };
        let turns = [
            turn("One", "", false),
            turn("Two", "web", false),
            turn("Three", "", false),
        ];
        // The third was answered while the page was still in the chat.
        let (gone, chat) = after(&turns, &|_| ());
        assert_eq!(gone, Some((false, vec![1, 2])));
        assert_eq!(left(&chat), ["One"]);
        // Neither a task nor a file name says where its words come from.
        let list = |data: &mut Value| {
            data["plan"] = json!([{"content":"Mail the keys","status":"pending"}]);
            data["touched"] = json!(["keys.txt"]);
        };
        let (_, chat) = after(&turns, &list);
        assert_eq!(
            (&chat.data["plan"], &chat.data["touched"]),
            (&json!([]), &json!([]))
        );
        let (gone, chat) = after(&[turn("One", "", false)], &list);
        assert_eq!(
            (gone, chat.data["touched"][0].as_str()),
            (None, Some("keys.txt"))
        );
        // A shared picture is text from outside too.
        let mut seen = turn("Two", "", false);
        seen["pictures"] = json!(true);
        let shown = [turn("One", "", false), seen, turn("Three", "", false)];
        assert_eq!(after(&shown, &|_| ()).0, Some((false, vec![1, 2])));
        let private = [turn("One", "", true), turn("Two", "", false)];
        assert_eq!(after(&private, &|_| ()).0, Some((false, vec![0, 1])));
        let own = [turn("One", "", false)];
        assert_eq!(after(&own, &|_| ()).0, None);
        // A summary of such text goes, with all that was answered after it.
        let (gone, chat) = after(&own, &|data| {
            data["summary"] = json!("A page said so.");
            data["summary_outside"] = json!(true);
        });
        assert_eq!(gone, Some((false, vec![0])));
        assert_eq!(chat.data["summary"], "");
        assert_eq!(chat.data["summary_outside"], false);
        // What was summarized before stays out of the next request.
        let (gone, chat) = after(&turns, &|data| {
            data["summary"] = json!("We talked.");
            data["summary_upto"] = json!(2);
        });
        assert_eq!(gone, Some((false, vec![1])));
        assert_eq!(left(&chat), ["One", "Three"]);
        assert_eq!(chat.summary_upto(), 1);
        assert_eq!(chat.data["summary"], "We talked.");
    }
}
