//! What the engine is given for a request (`jarvis_host/enginegiven.py`): the one place that says it,
//! for every front of the PC.

use std::path::Path;

use jarvis_operations::{INDEX, Operation, core, groups};
use jarvis_program::words::fill;
use jarvis_services::Place;
use jarvis_tools_memory::earlier;
use jiff::civil::Date;
use serde_json::{Map, Value, json};

use crate::{limits::Thinking, notes, said::SAID, setup::Setup};

/// Nothing asks before an action (ADR 0041): the gate decides each one.
const MODE: &str = "yolo";
/// The calls that the engine answers by itself.
const ENGINES_OWN: [&str; 3] = [REPLY, "todo_write", ASKS_FOR_TOOLS];
const REPLY: &str = "no_action";
const ASKS_FOR_TOOLS: &str = "use_tools";
const SWITCHES: &str = "switch_model";
const CORE: &str = "core";
/// Hundredths of an answer that a call takes at most when it cannot be split.
const WHOLE: u64 = 80;

/// What the model reads of the conversation before the request.
#[derive(Default)]
pub struct Before {
    /// The turns, as the engine takes them, and the summary of the older ones.
    pub turns: Vec<Value>,
    pub summary: String,
    pub is_summary_outside: bool,
    pub is_summary_private: bool,
    /// The tokens it may take, and those it does.
    pub budget: u64,
    pub cost: u64,
    /// The groups of tools that the last request had asked for.
    pub groups: Vec<String>,
    /// How many tokens the server counts for each that is counted here.
    pub ratio: f64,
}

/// What is asked for now.
pub struct Asked<'a> {
    pub request: &'a str,
    /// The session that the transcript has, or none.
    pub session: Option<&'a str>,
    /// The words, each with whose they are, as the engine takes them.
    pub parts: Vec<Value>,
    /// Data URLs.
    pub pictures: Vec<String>,
    /// The prompt with all that follows it.
    pub instructions: String,
    /// The language that replies are in, empty for English.
    pub language: &'a str,
    /// The words were spoken.
    pub is_heard: bool,
    /// What is left of the request's time.
    pub seconds: f64,
    /// How hard the model thinks at first.
    pub thinking: Option<&'a Thinking>,
}

/// The sessions of this program, and of its second profile, below the folder of the first.
const SESSIONS: &str = "transcripts";
const SANDBOX: &str = "sandbox";

/// The name of the time zone of this PC.
fn timezone() -> String {
    let zone = Path::new("/etc/localtime").canonicalize().ok();
    let name = zone.and_then(|zone| {
        Some(
            zone.strip_prefix("/usr/share/zoneinfo")
                .ok()?
                .to_str()?
                .to_owned(),
        )
    });
    name.unwrap_or_else(|| "UTC".into())
}

/// What the model is told of a call of which only the start arrived, whether that `was_used` or not.
pub(crate) fn part(tool: &Operation, reply_tokens: u64, was_used: bool) -> String {
    let letters = reply_tokens * INDEX.answer.token_characters as u64 / 100 * 100;
    let how = match &*tool.in_parts {
        "" => String::new(),
        how => format!(": {how}"),
    };
    let said = &SAID.calls[if was_used { "part_used" } else { "part_unused" }];
    fill(said, &[("how", &how), ("part", &(letters / 2).to_string())])
}

/// What the model is told of a call that the length of an answer cut.
fn cut(tool: &Operation, reply_tokens: u64) -> String {
    let said = &SAID.calls;
    let letters = reply_tokens * INDEX.answer.token_characters as u64 / 100 * 100;
    let most = tool
        .arguments()
        .find(|(name, _)| *name == "content")
        .and_then(|(_, schema)| schema["maxLength"].as_u64());
    let is_held = |size: u64| most.map_or(size, |most| size.min(most)).to_string();
    let note = fill(&said["cut"], &[("chars", &letters.to_string())]);
    let part = is_held(letters / 2);
    let appends = |schema: &Value| {
        let choices = schema["enum"].as_array();
        choices.is_some_and(|choices| choices.iter().any(|choice| choice == "append"))
    };
    if let Some((key, _)) = tool.arguments().find(|(_, schema)| appends(schema)) {
        return fill(
            &said["append"],
            &[("note", &note), ("part", &part), ("key", key)],
        );
    }
    if !tool.in_parts.is_empty() {
        let with = [("note", &*note), ("how", &tool.in_parts), ("part", &part)];
        return fill(&said["in_parts"], &with);
    }
    let whole = is_held(letters * WHOLE / 100 / 100 * 100);
    fill(&said["shorter"], &[("note", &note), ("whole", &whole)])
}

impl Setup {
    /// The prompt with the notes that follow it. What changes most comes last, so the server reads
    /// as little as it can again. `owner` is what the settings say of the user now.
    pub fn instructions(&self, place: &Place, today: Date, owner: &Value) -> String {
        let state = Path::new(&place.state);
        let said = [
            notes::day(today),
            notes::voice(&self.values["audio"]),
            notes::style(&state.join("persona.json")),
            notes::details(owner, "owner"),
            notes::remembered(&state.join("notes.json"), "owner"),
        ];
        self.prompt.clone() + &said.concat()
    }

    /// The list of earlier sessions for the user's own request, but the one named. It follows the
    /// instructions and stays as it is while a conversation goes on.
    pub fn earlier(&self, place: &Place, session: &str) -> String {
        if self.values["privacy"]["transcripts"] != true {
            return String::new();
        }
        let own = Path::new(&place.state).join(SESSIONS);
        if place.sandbox {
            return earlier::note(&[(SANDBOX, &own)], session);
        }
        let second = Path::new(&place.state).join(SANDBOX).join(SESSIONS);
        earlier::note(&[("live", &own), (SANDBOX, &second)], session)
    }

    /// Every tool that is offered. A tool that the settings switch off is not among them.
    fn told_tools(&self) -> Vec<Value> {
        let groups = groups(&self.tools);
        let is_core: Vec<_> = core(&self.tools).collect();
        let tools = self.tools.iter();
        let tools = tools.filter(|tool| self.limits.is_routed || tool.name != ASKS_FOR_TOOLS);
        let told = tools.map(|tool| {
            let name = &*tool.name;
            if ENGINES_OWN.contains(&name) {
                return json!({"name": name, "runs": "there"});
            }
            let own = groups
                .iter()
                .find(|group| group.tools.iter().any(|one| one == name));
            let group = own.filter(|_| self.limits.is_routed && !is_core.contains(&name));
            let mut targets = tool.target_arguments();
            targets.sort_unstable();
            let sorted = |names: &[String]| {
                let mut names = names.to_vec();
                names.sort_unstable();
                names
            };
            let mut definition = json!({
                "schema": tool.schema(),
                "group": group.map_or(CORE, |group| group.name),
                "effect": tool.side_effect,
                "targets": targets,
                "verbatim": sorted(&tool.verbatim),
                "origin": "own",
                "concurrent": tool.concurrent,
                "narrated": tool.narrated,
                "partial": tool.runs_cut,
                // The gate compares every call, and its refusals are the ones told.
                "checked": true,
                "clamped": sorted(&tool.clamped),
                "cut": cut(tool, self.limits.reply_tokens),
            });
            if name == SWITCHES {
                definition["alone"] = SAID.calls["alone"].clone().into();
            }
            json!({"name": name, "runs": "there", "definition": definition})
        });
        told.collect()
    }

    fn told_limits(&self, before: &Before, seconds: f64) -> Map<String, Value> {
        let limits = &self.limits;
        let levels: Vec<_> = limits.thinking.iter().chain(&limits.raised).collect();
        let of = |effort: &str| levels.iter().find(|level| level.effort == effort);
        let tokens = levels.iter().map(|level| level.tokens);
        let low = of("low")
            .map(|level| level.tokens)
            .or_else(|| tokens.clone().min());
        let high = of("high")
            .map(|level| level.tokens)
            .or_else(|| tokens.clone().max());
        let told = json!({
            "reply_tokens": limits.reply_tokens,
            "max_seconds": seconds.round_ties_even().max(1.0) as u64,
            "max_steps": limits.max_steps,
            "max_tool_calls": limits.max_tool_calls,
            "max_lookups": limits.max_lookups,
            // The chat was fitted before, so only a window that is really full makes room.
            "compact_percent": 100,
            "memory_tokens": before.budget.max(before.cost),
            "keep_work": limits.keeps_work,
        });
        let mut told = told.as_object().cloned().unwrap_or_default();
        if let (Some(low), Some(high @ 1..)) = (low, high) {
            told.insert("thinking_tokens".into(), low.into());
            told.insert("thinking_raised_tokens".into(), high.into());
        }
        told
    }

    /// The `start` of a request, in the form of `contracts/engine.json`.
    pub fn start(&self, before: &Before, asked: Asked<'_>) -> Value {
        let mut abilities = json!({
            "person": "the owner",
            "outside": "web",
            "cites": false,
            "pictures": self.sees,
            "strict_targets": true,
            "steps": true,
            "streams": true,
            "speaks": true,
            "hears": asked.is_heard,
        });
        if let Some(status) = SAID.status.get(asked.language) {
            abilities["status"] = json!(status);
        }
        let mut chat = json!({
            "turns": before.turns,
            "summary": before.summary,
            "summary_outside": before.is_summary_outside,
            "summary_private": before.is_summary_private,
        });
        if self.limits.is_routed {
            chat["groups"] = json!(before.groups);
        }
        json!({
            "request": asked.request,
            "session": asked.session.unwrap_or("voice"),
            "tools": self.told_tools(),
            "mode": MODE,
            "effort": asked.thinking.map_or("none", |level| level.effort),
            "window": self.limits.context_tokens,
            "vision": self.sees,
            "abilities": abilities,
            "limits": self.told_limits(before, asked.seconds),
            "chat": {"meta": {"token_ratio": before.ratio}, "data": chat},
            "instructions": {"system": asked.instructions},
            "timezone": timezone(),
            "parts": asked.parts,
            "pictures": asked.pictures,
        })
    }
}
