//! What a request may use, and the line it starts with.

use std::{fs, sync::LazyLock};

use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_contracts::CHOICES;
use jarvis_engine::agent::news_of;
use jarvis_settings::definition::DEFINITION;
use serde_json::{Map, Value, json};

use super::super::transcript::Picture;

type Object = Map<String, Value>;

const EFFORTS: [&str; 4] = CHOICES.at("effort").names();
const USUAL_EFFORT: &str = "high";
/// What one long run has instead of the chat's own, where that is as it ships.
pub const OF_A_LONG_RUN: [&str; 6] = [
    "max_steps",
    "max_tool_calls",
    "max_seconds",
    "tool_text_chars",
    "reply_tokens",
    "memory_tokens",
];
/// What a server may set for its accounts. Any other name is left out.
const SET: [&str; 13] = [
    "max_seconds",
    "max_steps",
    "max_tool_calls",
    "max_lookups",
    "thorough_seconds",
    "thorough_lookups",
    "no_progress_calls",
    "reply_tokens",
    "tool_text_chars",
    "memory_tokens",
    "auto_compact_percent",
    "thinking_tokens",
    "thinking_raised_tokens",
];
const MOST: f64 = 1e7;
/// The most the engine takes.
const NO_LIMIT_S: u64 = 86_400;
const DAY_S: f64 = 86_400.0;
/// Starting and stopping a request, beyond the budgets it runs under.
const MARGIN_S: f64 = 120.0;
const ZONE: &str = "/etc/localtime";
const ZONES: &str = "/usr/share/zoneinfo";
/// The tools of the engine that run beside the workspace.
pub const HERE: [&str; 12] = [
    "calculate",
    "list_files",
    "read_file",
    "run_command",
    "command_output",
    "stop_command",
    "search_files",
    "write_file",
    "read_guide",
    "use_tools",
    "no_action",
    "todo_write",
];

/// The budgets of the server's settings, `[chat]` and `[coding.chat]`. They hold for every account.
#[derive(Clone, Debug, Default)]
pub struct Limits {
    pub chat: Object,
    pub coding: Object,
    /// The longest one command may run, in seconds.
    pub shell_s: u64,
}

/// What a key is when no file names it.
pub fn shipped(key: &str) -> Value {
    let node = DEFINITION.settings.at(key);
    node.and_then(|node| node.default.clone())
        .unwrap_or_default()
}

pub fn is_budget(name: &str, value: &Value) -> bool {
    if name == "auto_compact_percent" {
        return value.as_u64().is_some_and(|it| (1..=100).contains(&it));
    }
    let number = value.as_f64();
    value.is_null() || number.is_some_and(|it| (0.0..=MOST).contains(&it))
}

fn is_same(one: &Value, other: &Value) -> bool {
    one.as_f64() == other.as_f64()
}

/// What one request may use, by the names of `[chat]`.
#[derive(Clone, Debug)]
pub struct Budgets(Object);

impl Budgets {
    pub fn of(limits: &Limits) -> Self {
        let set = |section: &str, given: &Object, name: &str| {
            let given = given.get(name).filter(|value| is_budget(name, value));
            // A value is one of the section's own only when the section has the key.
            let key = format!("{section}.{name}");
            let is_known = DEFINITION.settings.at(&key).is_some();
            let given = given.filter(|_| is_known).cloned();
            given.unwrap_or_else(|| shipped(&key))
        };
        let budget = |name: &str| {
            let own = set("chat", &limits.chat, name);
            if !OF_A_LONG_RUN.contains(&name) || !is_same(&own, &shipped(&format!("chat.{name}"))) {
                return own;
            }
            let long = set("coding.chat", &limits.coding, name);
            if long.is_null() { own } else { long }
        };
        Self(
            SET.map(|name| (name.to_owned(), budget(name)))
                .into_iter()
                .collect(),
        )
    }

    /// A budget as the whole number that the engine reads. None: it is not set.
    pub fn whole(&self, name: &str) -> Option<u64> {
        self.given(name).filter(|value| *value != 0)
    }

    /// The same where 0 is a number like others.
    fn given(&self, name: &str) -> Option<u64> {
        let value = self.0.get(name)?.as_f64()?;
        #[expect(
            clippy::cast_possible_truncation,
            clippy::cast_sign_loss,
            reason = "0 to 10^7"
        )]
        Some(value as u64)
    }
}

impl Budgets {
    /// A budget of time, 0 when it is not set.
    pub fn seconds(&self, name: &str) -> f64 {
        self.0.get(name).and_then(Value::as_f64).unwrap_or(0.0)
    }
}

/// How long the server waits for a request at most: its longest budget, and the time around it.
pub fn longest_s(limits: &Limits) -> f64 {
    let budget = |of: &Object, name: &str| {
        let value = of.get(name)?;
        (!value.is_string()).then(|| value.as_f64().unwrap_or(DAY_S))
    };
    let budgets = [
        budget(&limits.chat, "max_seconds"),
        budget(&limits.chat, "thorough_seconds"),
        budget(&limits.coding, "max_seconds"),
    ];
    budgets.into_iter().flatten().fold(0.0, f64::max) + MARGIN_S
}

/// The effort a request starts at. One with pictures looks at them with the most it may think.
pub fn starts_at(asked: &str, has_pictures: bool) -> String {
    let asked = if asked.is_empty() {
        USUAL_EFFORT
    } else {
        asked
    };
    let shipped = |name| shipped(name).as_str().unwrap_or_default().to_owned();
    let (level, most) = (shipped("chat.thinking"), shipped("chat.thinking_max"));
    let place = |effort: &str| EFFORTS.iter().position(|known| *known == effort);
    let (level, most) = match place(asked) {
        None => (level, most),
        // A ceiling below it is raised to it.
        Some(_) if place(&most) < place(asked) => (asked.to_owned(), asked.to_owned()),
        Some(_) => (asked.to_owned(), most),
    };
    if has_pictures { most } else { level }
}

/// The context that the model server serves, or the usual one when nobody can say.
pub fn window(served: Option<u64>) -> u64 {
    static USUAL: LazyLock<(f64, f64, u64)> = LazyLock::new(|| {
        let node = DEFINITION.settings.at("strata.context");
        let limits = node.map(|node| (node.limits.min, node.limits.max));
        let (least, most) = limits.unwrap_or_default();
        let usual = shipped("strata.context").as_u64().unwrap_or_default();
        (least.unwrap_or(0.0), most.unwrap_or(f64::MAX), usual)
    });
    #[expect(clippy::cast_precision_loss, reason = "a window is far below 2^52")]
    let fits = |window: &u64| (USUAL.0..=USUAL.1).contains(&(*window as f64));
    served.filter(fits).unwrap_or(USUAL.2)
}

/// The name of this computer's time zone: a sandbox's own clock is in UTC.
pub fn timezone() -> String {
    let zone = fs::canonicalize(ZONE).ok();
    let name = zone.and_then(|zone| Some(zone.strip_prefix(ZONES).ok()?.to_str()?.to_owned()));
    name.filter(|name| !name.is_empty())
        .unwrap_or_else(|| "UTC".to_owned())
}

pub fn data_url(picture: &Picture) -> String {
    let data = BASE64_STANDARD.encode(&picture.data);
    format!("data:{};base64,{data}", picture.mime)
}

/// What a request is made of, for the engine.
pub struct Start<'a> {
    pub request: &'a str,
    /// The name of the request in the log.
    pub logged: &'a str,
    pub session: &'a str,
    /// The user's words, and those that were added before the engine began.
    pub words: Vec<&'a str>,
    /// What stands beside them: which pictures there are, and what the memory holds.
    pub beside: Vec<String>,
    pub pictures: &'a [Picture],
    pub effort: String,
    /// Where the user is, or "" for where this computer is.
    pub timezone: &'a str,
    pub window: u64,
    pub sees: bool,
    pub shell_s: u64,
    pub chat: &'a Object,
    /// What else the chat keeps for the engine (`chat::known`).
    pub known: &'a Object,
    /// Only the chat is summed up, with this kept in mind. No tool is offered then.
    pub compact: Option<&'a str>,
    pub shut: &'a Value,
    /// How long a command may go on beside the chat, if it may.
    pub background_s: Option<u64>,
    /// What those of earlier requests had to tell.
    pub news: Vec<String>,
    /// What a request goes on with that a restart cut.
    pub resume: Option<Value>,
}

impl Start<'_> {
    /// The line. `said` is what the profile's own Jarvis is told and may do.
    pub fn line(self, budgets: &Budgets, said: &Object) -> Value {
        let part = |text: &str, origin: &str| json!({"text": text, "origin": origin});
        // What began by itself has no words of the user.
        let words = self.words.iter().filter(|text| news_of(text).is_none());
        let words = words.map(|text| part(text, "user"));
        let parts: Vec<_> = words
            .chain(self.beside.iter().map(|text| part(text, "own")))
            .collect();
        let pictures: Vec<_> = self.pictures.iter().map(data_url).collect();
        let prompt = said.get("prompt").and_then(Value::as_str).unwrap_or("");
        let there = said.get("tools").and_then(Value::as_array);
        let mut there = there.into_iter().flatten().filter_map(name);
        let has_preview = there.any(|name| name == "browser_preview");
        let known = |name: &str| self.known.get(name).cloned();
        let meta = known("token_ratio").map(|ratio| ("token_ratio", ratio));
        let mut line = json!({
            "type": "start",
            "request": self.request,
            "session": if self.session.is_empty() { self.request } else { self.session },
            "parts": parts,
            "pictures": pictures,
            "checks": true,
            "mode": "yolo",
            "effort": self.effort,
            "window": self.window,
            "vision": self.sees,
            "abilities": {
                "channel": "web",
                "os": "Linux",
                "outside": "web",
                "unattended": true,
                "waits": true,
                "wakes": true,
                // Only a preview opens what a command serves.
                "live_apps": has_preview,
                "streams": true,
                "steps": true,
                "shown": true,
                "checkpoints": true,
                "pictures": self.sees,
            },
            "background_s": self.background_s,
            "news": self.news,
            "limits": limits(budgets, self.shell_s),
            "chat": {"data": self.chat, "meta": Value::from_iter(meta)},
            "timezone": if self.timezone.is_empty() { timezone() } else { self.timezone.to_owned() },
            "shut": self.shut,
            "tools": tools(said),
            "instructions": {"system": prompt},
        });
        if let Some(tried) = known("tried") {
            line["chat"]["tried"] = tried;
        }
        if let Some(focus) = self.compact {
            line["compact"] = focus.into();
            line["tools"] = json!([]);
        }
        if !self.logged.is_empty() {
            line["log_request"] = self.logged.into();
        }
        if let Some(resume) = self.resume {
            line["resume"] = resume;
        }
        line
    }
}

fn limits(budgets: &Budgets, shell_s: u64) -> Object {
    let whole = |name| budgets.whole(name);
    // Never less than what a lower effort has.
    let raised = whole("thinking_tokens").max(whole("thinking_raised_tokens"));
    let named = [
        ("reply_tokens", whole("reply_tokens")),
        ("thinking_tokens", whole("thinking_tokens")),
        ("thinking_raised_tokens", raised),
        ("max_steps", whole("max_steps")),
        ("max_tool_calls", whole("max_tool_calls")),
        ("no_progress_calls", whole("no_progress_calls")),
        ("tool_text_chars", whole("tool_text_chars")),
        ("memory_tokens", budgets.given("memory_tokens")),
        ("max_seconds", whole("max_seconds").or(Some(NO_LIMIT_S))),
        ("compact_percent", whole("auto_compact_percent")),
        ("command_seconds", Some(shell_s)),
    ];
    let named = named.into_iter();
    named
        .filter_map(|(name, value)| Some((name.to_owned(), value?.into())))
        .collect()
}

/// The name of a tool as the profile's Jarvis defines it.
pub fn name(definition: &Value) -> Option<&str> {
    let name = definition["schema"]["function"]["name"].as_str();
    name.filter(|name| !name.is_empty())
}

/// The tools of a request: the engine's own but for those shut, then those that run beside it.
fn tools(said: &Object) -> Vec<Value> {
    let is_out = |name: &str| said.get("without").is_some_and(|it| it.get(name).is_some());
    // Without commands there are none to read or to stop, and the engine takes neither tool alone.
    let of_commands = |name: &str| matches!(name, "command_output" | "stop_command");
    let is_shut = |name: &str| is_out(name) || of_commands(name) && is_out("run_command");
    let here = HERE.into_iter().filter(|name| !is_shut(name)).map(|name| {
        let mut tool = json!({"name": name, "runs": "here"});
        let words = said.get("described").and_then(|it| it.get(name));
        if let Some(words) = words.filter(|it| it.as_str().is_some_and(|it| !it.is_empty())) {
            tool["description"] = words.clone();
        }
        tool
    });
    let there = said.get("tools").and_then(Value::as_array);
    let there = there.into_iter().flatten().filter_map(|definition| {
        let name = name(definition)?;
        Some(json!({"name": name, "runs": "there", "definition": definition}))
    });
    here.chain(there).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn limits(chat: &Value, coding: &Value) -> Limits {
        let named = |given: &Value| given.as_object().cloned().unwrap_or_default();
        Limits {
            chat: named(chat),
            coding: named(coding),
            shell_s: 60,
        }
    }

    #[test]
    fn a_budget_is_the_servers_or_that_of_a_long_run() {
        let own = limits(&json!({"max_steps": 3}), &json!({"max_steps": 500}));
        assert_eq!(Budgets::of(&own).whole("max_steps"), Some(3));
        let long = limits(&json!({}), &json!({"max_steps": 500}));
        assert_eq!(Budgets::of(&long).whole("max_steps"), Some(500));
        // What the chat has as it ships counts as not set.
        let same = limits(
            &json!({"max_steps": shipped("chat.max_steps")}),
            &json!({"max_steps": 500}),
        );
        assert_eq!(Budgets::of(&same).whole("max_steps"), Some(500));
        // Only some budgets are those of a long run.
        let other = limits(&json!({}), &json!({"max_lookups": 77}));
        let usual = Budgets::of(&Limits::default());
        assert_eq!(
            Budgets::of(&other).whole("max_lookups"),
            usual.whole("max_lookups")
        );
    }

    #[test]
    fn a_budget_that_is_none_is_left_out() {
        let usual = Budgets::of(&Limits::default());
        for bad in [json!(-1), json!("9"), json!(1e8), json!([1])] {
            let budgets = Budgets::of(&limits(&json!({"max_lookups": bad}), &json!({})));
            assert_eq!(
                budgets.whole("max_lookups"),
                usual.whole("max_lookups"),
                "{bad}"
            );
        }
        let none = Budgets::of(&limits(
            &json!({"max_seconds": 0}),
            &json!({"max_seconds": 0}),
        ));
        assert_eq!(super::limits(&none, 60)["max_seconds"], NO_LIMIT_S);
        for (percent, kept) in [(json!(101), false), (json!(0), false), (json!(70), true)] {
            let budgets = Budgets::of(&limits(
                &json!({"auto_compact_percent": percent}),
                &json!({}),
            ));
            assert_eq!(
                budgets.whole("auto_compact_percent") == Some(70),
                kept,
                "{percent}"
            );
            // The engine goes by it.
            let told = &super::limits(&budgets, 60)["compact_percent"];
            assert_eq!(*told == 70, kept, "{percent}");
        }
    }

    #[test]
    fn thinking_never_has_less_than_at_a_lower_effort() {
        let chat = json!({"thinking_tokens": 9000, "thinking_raised_tokens": 100});
        let line = super::limits(&Budgets::of(&limits(&chat, &json!({}))), 60);
        assert_eq!(line["thinking_raised_tokens"], 9000);
    }

    #[test]
    fn a_chat_that_may_remember_nothing_is_not_one_without_a_limit() {
        let told = |tokens| {
            let chat = json!({"memory_tokens": tokens});
            super::limits(
                &Budgets::of(&limits(&chat, &json!({"memory_tokens": null}))),
                60,
            )
        };
        assert_eq!(told(json!(0))["memory_tokens"], 0);
        assert!(!told(Value::Null).contains_key("memory_tokens"));
    }

    #[test]
    fn a_request_may_last_as_long_as_its_longest_budget() {
        let long = |chat, coding| longest_s(&limits(&chat, &coding));
        assert!(
            (long(json!({"max_seconds": 60}), json!({"max_seconds": 900})) - 1020.0).abs() < 1e-9
        );
        assert!((long(json!({"thorough_seconds": 70}), json!({})) - 190.0).abs() < 1e-9);
        // Without a limit it is a day.
        assert!((long(json!({"max_seconds": null}), json!({})) - DAY_S - MARGIN_S).abs() < 1e-9);
    }

    #[test]
    fn pictures_are_looked_at_with_the_most() {
        let most = shipped("chat.thinking_max");
        assert_eq!(starts_at("low", false), "low");
        assert_eq!(starts_at("low", true), most);
        assert_eq!(starts_at("", false), USUAL_EFFORT);
        assert_eq!(starts_at("no effort", false), shipped("chat.thinking"));
        assert_eq!(starts_at(EFFORTS[3], true), EFFORTS[3]);
    }

    #[test]
    fn a_window_nobody_can_serve_is_the_usual_one() {
        let usual = window(None);
        assert_eq!(shipped("strata.context"), usual);
        assert_eq!([window(Some(7)), window(Some(u64::MAX))], [usual, usual]);
        assert_eq!(window(Some(8192)), 8192);
    }
}
