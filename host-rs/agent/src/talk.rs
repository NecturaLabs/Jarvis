//! What a front goes on with from one request to the next: the conversation, and what belongs to it. One
//! that answers a single request has a new one each time.

use std::{
    collections::{HashMap, HashSet},
    path::Path,
    sync::{Arc, LazyLock},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use jarvis_contracts::Json;
use jarvis_gate::{Args, Request};
use jarvis_operations::groups;
use jarvis_records::typed;
use jarvis_services::Mode;
use regex::Regex;
use rustix::time::{ClockId, clock_gettime};
use serde::Deserialize;
use serde_json::Value;

use crate::{
    ahead::Ahead,
    call::{Call, brought},
    calls::origins,
    conversation::{self, Conversation, Exchange, whole},
    endings,
    gate::Rules,
    limits::Limits,
    notes::Owner,
    room::for_memory,
    setup::Setup,
    shared::Shared,
    start::Before,
    tool::{Group, prefix},
    turn::{Remembered, Turn, words_of},
};

/// The origins of outside text that a request does not read itself but remembers.
pub(crate) const MEMORY: &str = "memory";
const LISTING: &str = "process";
/// How a request and its reply went, in the voice's own conversation.
const VOICE: &str = "voice";
const SCHEDULED: &str = "scheduled";
/// A result of a search in other conversations begins so.
const OF_OTHERS: &str = "<data origin=\"transcript\"";
/// And one with what was heard in PC audio, which is kept no longer than its request (ADR 0015).
const HEARD: &str = "<data origin=\"pc_audio\">";
const NOT_KEPT: Json = Json::new(include_str!("../../../contracts/texts.json"))
    .at("pc_audio")
    .at("not_kept");
const REPLIES: &str = "no_action";

pub(crate) type Tools = Vec<Box<dyn Group>>;

/// What the voice service changed since the settings were read.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Live {
    /// The voice that it speaks in. Empty for the one of the settings.
    pub voice: String,
    /// Whether it hears what the PC plays. None: as in the settings.
    pub hears_pc: Option<bool>,
}

impl Live {
    fn changes(&self) -> impl Iterator<Item = (&'static str, Value)> {
        let voice = (!self.voice.is_empty()).then(|| ("voice", (*self.voice).into()));
        let hears_pc = self.hears_pc.map(|is_on| ("listen_to_pc", is_on.into()));
        voice.into_iter().chain(hears_pc)
    }

    /// Whether `[audio]` says the same.
    pub(crate) fn is_in(&self, audio: &Value) -> bool {
        self.changes().all(|(name, value)| audio[name] == value)
    }

    pub(crate) fn put_into(&self, audio: &mut Value) {
        for (name, value) in self.changes() {
            audio[name] = value;
        }
    }
}

pub struct Talk {
    pub conversation: Conversation,
    /// After so many seconds without a request it is forgotten. 0 is never.
    idle: f64,
    /// When the last request ended, by a clock that also runs while the PC sleeps.
    pub(crate) last: Option<Duration>,
    /// How many tokens the server counts for each that is counted here.
    pub(crate) ratio: f64,
    /// The tokens of what each of its requests begins with.
    pub(crate) fixed: u64,
    /// The groups of tools that its last request had.
    pub(crate) loaded: Vec<String>,
    pub(crate) introduced: HashSet<String>,
    /// The mode it is in, and what was made for each mode it was in.
    pub(crate) now: Option<Arc<Setup>>,
    pub(crate) made: Vec<Arc<Setup>>,
    pub(crate) tools: Vec<(Mode, Tools)>,
    /// The list of earlier sessions, and the session for which it was made.
    pub(crate) earlier: Option<(String, String)>,
    pub(crate) ahead: Ahead,
    /// The file that a running voice service keeps it in.
    pub(crate) shared: Option<Shared>,
    /// What was said by others whom the voice service hears in PC audio.
    pub(crate) call: Call,
    /// How Jarvis talked in the last request.
    pub(crate) style: Option<String>,
    pub(crate) owner: Owner,
    pub live: Live,
}

pub(crate) fn now() -> Duration {
    Duration::try_from(clock_gettime(ClockId::Boottime)).unwrap_or_default()
}

/// Seconds since 1970.
pub(crate) fn today() -> f64 {
    let since = SystemTime::now().duration_since(UNIX_EPOCH);
    since.unwrap_or_default().as_secs_f64()
}

impl Talk {
    pub(crate) fn new(idle: f64) -> Self {
        Self {
            conversation: Conversation::default(),
            idle,
            last: None,
            ratio: 1.0,
            fixed: 0,
            loaded: Vec::new(),
            introduced: HashSet::new(),
            now: None,
            made: Vec::new(),
            tools: Vec::new(),
            earlier: None,
            ahead: Ahead::default(),
            shared: None,
            call: Call::default(),
            style: None,
            owner: Owner::default(),
            live: Live::default(),
        }
    }

    /// A conversation that works with these in their modes, whatever the settings say. For a test's own
    /// tools. One that is `shared` is kept in the folder of that name, until nobody went on for so long.
    pub fn with(setups: Vec<Setup>, shared: Option<(&Path, f64)>) -> Self {
        let made: Vec<_> = setups.into_iter().map(Arc::new).collect();
        let idle = made.first().map_or(0.0, |setup| setup.limits.memory_idle_s);
        let mut talk = Self::new(idle);
        talk.made = made;
        talk.shared = shared.map(|(folder, idle)| Shared::new(folder, idle));
        talk
    }

    pub fn save(&self, file: &Path) -> std::io::Result<()> {
        self.conversation.save(file)
    }

    pub fn load(&mut self, file: &Path) -> bool {
        self.last = None;
        self.conversation.load(file)
    }

    /// Forgets the conversation when nobody went on with it for long. True when there was one.
    pub(crate) fn expire(&mut self, now: Duration) -> bool {
        self.call.expire(now);
        let is_over = |last: Duration| now.saturating_sub(last).as_secs_f64() > self.idle;
        if self.shared.is_some() || self.idle <= 0.0 || !self.last.is_some_and(is_over) {
            return false;
        }
        let had = !self.conversation.is_empty();
        self.conversation.clear();
        had
    }

    /// Gives the conversation the room that it has beside the rest of a question.
    pub(crate) fn makes_room(&mut self, limits: &Limits) {
        self.conversation.budget = for_memory(limits, self.fixed, self.ratio);
        self.call.conversation.budget = self.conversation.budget;
    }

    /// The conversation that a request is given: the user's, or that of a call.
    pub(crate) fn given(&mut self, is_call: bool) -> &mut Conversation {
        if is_call {
            &mut self.call.conversation
        } else {
            &mut self.conversation
        }
    }

    /// The groups of tools that a request begins with when it goes on with the conversation.
    pub(crate) fn goes_on_with(&self, setup: &Setup, is_call: bool) -> Vec<String> {
        if !setup.limits.is_routed {
            return Vec::new();
        }
        let groups = groups(&setup.tools);
        let is_there = |name: &&String| groups.iter().any(|group| group.name == **name);
        let loaded = if is_call {
            &self.call.loaded
        } else {
            &self.loaded
        };
        loaded.iter().filter(is_there).cloned().collect()
    }

    /// What the engine is given of the conversation, of which a request reads what was `seen`.
    pub(crate) fn before(&self, seen: &Conversation, groups: Vec<String>) -> Before {
        Before {
            turns: seen.turns.iter().map(Exchange::told).collect(),
            summary: seen.summary.clone(),
            is_summary_outside: seen.is_summary_outside,
            is_summary_private: seen.is_summary_private,
            budget: seen.budget,
            cost: seen.cost(),
            groups,
            ratio: self.ratio,
        }
    }

    /// Keeps a request that ended, and the reply to it. What the model wrote while words from outside were
    /// in the conversation may repeat them, and is marked as that for good. Returns its name.
    pub(crate) fn remember(
        &mut self,
        request: String,
        reply: String,
        turn: &Turn,
        when: f64,
    ) -> String {
        let conversation = &self.conversation;
        let mut outside = turn.outside.clone();
        if turn.has_written && ["", LISTING].contains(&&*outside) {
            if conversation.holds_outside_but(&[LISTING]) {
                outside = MEMORY.into();
            } else if conversation.holds_outside_but(&[]) {
                outside = LISTING.into();
            }
        }
        let is_own = outside.is_empty();
        let name = Exchange::new_name();
        let how = self.shared.as_ref().map_or("", |_| VOICE);
        let is_job = turn.request.scheduled && !how.is_empty();
        self.conversation.turns.push(Exchange {
            request,
            reply,
            is_private: turn.request.private && !is_own,
            work: turn.work.clone(),
            thought: if is_own && !turn.is_stopped {
                turn.thought.clone()
            } else {
                String::new()
            },
            outside,
            when,
            name: name.clone(),
            said: if is_job { SCHEDULED } else { how }.into(),
            answered: how.into(),
            ..Exchange::did(turn)
        });
        self.last = Some(now());
        name
    }
}

/// Notes in a request what of the conversation before it came from outside.
pub(crate) fn note(request: &mut Request, conversation: &Conversation) {
    let mark = if conversation.holds_outside_but(&origins("on_the_pc")) {
        Some(MEMORY)
    } else if conversation.holds_outside_but(&[LISTING]) {
        Some("memory-own") // files, commands and skills of this PC alone
    } else {
        let has_listing = conversation.holds_outside_but(&[]);
        has_listing.then_some("memory-process")
    };
    let is_private = conversation.holds_private();
    let private = is_private.then_some("memory-private");
    for origin in mark.into_iter().chain(private) {
        brought(request, origin, String::new());
    }
    request.private |= is_private;
}

fn text<'v>(value: &'v Value, name: &str) -> &'v str {
    value[name].as_str().unwrap_or_default()
}

fn calls(message: &Value) -> impl Iterator<Item = &Value> {
    let is_the_models = message["role"] == "assistant";
    let calls = message["tool_calls"].as_array().filter(|_| is_the_models);
    calls.into_iter().flatten()
}

/// What a request knows of the calls in the messages before it.
pub(crate) fn remembered(messages: &[Value], rules: &Rules) -> Remembered {
    let results = || messages.iter().filter(|message| message["role"] == "tool");
    let is_of_others = |result: &&Value| {
        let words = text(result, "content").trim_start();
        words.starts_with(OF_OTHERS)
    };
    let id = |result| text(result, "tool_call_id");
    let answered: HashSet<&str> = results().map(id).collect();
    let others: HashSet<&str> = results().filter(is_of_others).map(id).collect();
    let mut known = Remembered::default();
    for call in messages.iter().flat_map(calls) {
        let (function, id) = (&call["function"], text(call, "id"));
        let written = text(function, "arguments");
        if !others.contains(id) {
            known.words.extend(words_of(written));
        }
        let args = if written.is_empty() { "{}" } else { written };
        let args = serde_json::from_str::<Args>(args).ok();
        if let Some(args) = args.filter(|_| answered.contains(id)) {
            known
                .calls
                .insert(rules.digest(text(function, "name"), &args));
        }
    }
    let own = results().filter(|result| !others.contains(id(result)));
    known
        .words
        .extend(own.flat_map(|result| words_of(text(result, "content"))));
    known
}

/// Where what stands before a remembered reply ends: notes on what was done, and the mark of data. A model
/// may have copied such a note into its reply.
fn head(words: &str) -> usize {
    static NOTE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\A(?i)\[(?:actions taken|looked up):").expect("a pattern"));
    static MARK: LazyLock<Regex> = LazyLock::new(|| {
        let origin = r#"(?:<|&lt;)data origin="[a-z_]*"(?:>|&gt;)"#;
        let shared = conversation::marks().map(|mark| regex::escape(&format!("({mark})")));
        let marks: Vec<_> = shared
            .chain([origin.into(), r"no_action\s*:".into()])
            .collect();
        Regex::new(&format!(r"\A(?i)(?:{})", marks.join("|"))).expect("a pattern")
    });
    let mut at = 0;
    loop {
        let rest = &words[at..];
        let end = if NOTE.is_match(rest) {
            let mut depth = 0;
            let mut ends = rest.bytes().enumerate().filter(|(_, byte)| {
                depth += i32::from(*byte == b'[') - i32::from(*byte == b']');
                depth == 0
            });
            let end = ends.next().map(|(end, _)| end);
            end.or_else(|| rest.find(']')).map(|end| end + 1)
        } else {
            MARK.find(rest).map(|mark| mark.end())
        };
        let Some(end) = end else {
            return at;
        };
        let after = &rest[end..];
        at += end + after.len() - after.trim_start().len();
    }
}

/// The texts before a request whose numbers somebody gave the model, the newest first. What the model or
/// Jarvis put there themselves is none.
pub(crate) fn given(messages: &[Value], tools: &Tools) -> Vec<Arc<str>> {
    let named = messages.iter().flat_map(calls);
    let named = named.map(|call| (text(call, "id"), text(&call["function"], "name")));
    let named: HashMap<&str, &str> = named.collect();
    let failed: Vec<_> = (0..5).map(|at| format!("{}:", prefix(at))).collect();
    let given = messages.iter().rev().filter_map(|message| {
        let words = text(message, "content");
        match text(message, "role") {
            "assistant" => Some(&words[head(words)..]),
            "tool" if failed.iter().any(|start| words.starts_with(start)) => None,
            "tool" => {
                let name = named.get(text(message, "tool_call_id"));
                let group = name.and_then(|name| tools.iter().find(|group| group.has(name)));
                Some(group.map_or(words, |group| group.answer_in(words)))
            }
            _ => Some(words),
        }
    });
    given.map(Into::into).collect()
}

/// What the conversation keeps of the work of a request: its calls that all came back, without passwords and
/// without what was heard.
pub(crate) fn kept(mut work: Vec<Value>) -> Vec<Value> {
    work.truncate(whole(&work));
    for message in &mut work {
        *message = typed::message(message);
        let is_heard = message["role"] == "tool" && text(message, "content").starts_with(HEARD);
        if is_heard {
            message["content"] = format!("{HEARD}{}</data>", NOT_KEPT.words()).into();
        }
        if let Some(parts) = message["content"]
            .as_array()
            .filter(|_| message["role"] == "user")
        {
            let words = parts.iter().filter(|part| part["type"] == "text");
            let words: Vec<_> = words.map(|part| text(part, "text")).collect();
            let words = format!("{} (the picture itself was not kept)", words.join(" "));
            message["content"] = words.trim().into();
        }
        if let Some(message) = message.as_object_mut() {
            message.remove("reasoning_content");
        }
    }
    // The reply's own call at the end says what the reply says.
    let last = work
        .iter()
        .rposition(|message| calls(message).next().is_some());
    if let Some(last) = last {
        let is_reply = calls(&work[last]).all(|call| call["function"]["name"] == REPLIES);
        if is_reply && work[last + 1..].iter().all(|it| it["role"] == "tool") {
            work.truncate(last);
        }
    }
    work
}

/// How a reply is remembered: with a mark when the user stopped it.
pub(crate) fn as_said(reply: &str, is_stopped: bool) -> String {
    if is_stopped {
        let words = format!("{reply} {}", endings::mark());
        return words.trim().into();
    }
    reply.into()
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    fn call(id: &str, name: &str, args: &Value) -> Value {
        let function = json!({"name": name, "arguments": args.to_string()});
        json!({"id": id, "type": "function", "function": function})
    }

    /// In a time namespace of its own, where only the clock that runs on during sleep is eight hours ahead. A
    /// computer that allows none at least tells how long it has been on by that clock. A run that must not
    /// skip the rest sets `JARVIS_NEEDS_SANDBOX`.
    #[test]
    fn a_night_asleep_counts_as_a_silence() {
        const SLEPT: &str = "JARVIS_TEST_SLEPT";
        let ahead = |clock: Duration| now().as_secs_f64() - clock.as_secs_f64();
        if std::env::var_os(SLEPT).is_some() {
            let awake = Duration::try_from(clock_gettime(ClockId::Monotonic)).unwrap();
            assert!(ahead(awake) >= 8.0 * 3600.0, "{}", ahead(awake));
            return;
        }
        let up = std::fs::read_to_string("/proc/uptime").unwrap();
        let up = up.split(' ').next().unwrap().parse().unwrap();
        assert!(ahead(Duration::from_secs_f64(up)).abs() < 60.0);
        let apart = |program: &str| {
            let mut apart = std::process::Command::new("unshare");
            apart.args(["--user", "--map-root-user", "--time", "--boottime", "28800"]);
            apart.arg("--fork").arg(program).env(SLEPT, "1");
            apart
        };
        if !apart("true").output().is_ok_and(|it| it.status.success()) {
            let is_needed = std::env::var_os("JARVIS_NEEDS_SANDBOX").is_some();
            assert!(!is_needed, "unshare makes no time namespace here");
            eprintln!("a night asleep was not tried: no time namespaces here");
            return;
        }
        let own = std::env::current_exe().unwrap();
        let name = "talk::tests::a_night_asleep_counts_as_a_silence";
        let ended = apart(own.to_str().unwrap())
            .args(["--exact", name])
            .output();
        let said = String::from_utf8(ended.unwrap().stdout).unwrap();
        assert!(said.contains("1 passed"), "{said}");
    }

    #[test]
    fn the_work_that_stays_is_whole_and_without_what_nobody_may_keep() {
        let types = json!({"action": "type", "text": "a password", "ref": "e1"});
        let looks = call("2", "read_file", &json!({"path": "~/a"}));
        let work = vec![
            json!({"role": "assistant", "content": "", "reasoning_content": "Hm.",
                   "tool_calls": [call("1", "browser_act", &types)]}),
            json!({"role": "tool", "tool_call_id": "1", "content": format!("{HEARD}A song</data>")}),
            json!({"role": "user", "content": [{"type": "text", "text": "It shows"},
                                               {"type": "image_url", "image_url": {"url": "data:"}}]}),
            json!({"role": "assistant", "content": "", "tool_calls": [looks]}),
        ];
        let kept = json!(kept(work));
        assert_eq!(kept.as_array().map(Vec::len), Some(3), "{kept}");
        let words = kept.to_string();
        for gone in ["a password", "A song", "Hm.", "image_url"] {
            assert!(!words.contains(gone), "{gone}: {words}");
        }
        assert!(words.contains("It shows (the picture itself was not kept)"));
    }
}
