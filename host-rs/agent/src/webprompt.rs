//! The system prompt of Jarvis Web, whose user is somebody at a browser.

use std::{collections::BTreeSet, sync::LazyLock};

use jarvis_contracts::work;
use jarvis_operations::{Channel, Operation, part};
use jarvis_program::words::fill;
use jarvis_settings::words::strip;
use regex::Regex;
use serde_json::{Map, Value};

use crate::{
    prompt::{numbers, offered_lines, tens, text, told},
    said::{SAID, template},
};

/// How the user writes, and how the reply is shown.
const TYPES: &str = "The user types to you in a browser chat. Reply in Markdown.\n{format}\n";

/// Who asks, and with what.
pub struct Asks<'a> {
    /// The settings of the account, as a request of the web runs under them.
    pub values: &'a Map<String, Value>,
    pub tools: &'a [Operation],
    /// Tools the model has that another program runs.
    pub elsewhere: &'a [&'a str],
    /// Whether the account is of whom this Jarvis belongs to.
    pub is_owner: bool,
    /// Whether the model can be shown pictures.
    pub sees: bool,
    pub window: u64,
    pub version: &'a str,
}

/// Jarvis's own words for somebody who need not be the owner.
fn for_user(words: &str) -> String {
    static OWNER: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"\b([Tt])he(\s+)owner\b").expect("it is written here"));
    let words = OWNER.replace_all(words, "${1}he${2}user");
    words.replace("- Owner:", "- User:")
}

/// How Jarvis comes across. What the user wrote of it is told as their words, not as what it is.
fn persona(persona: &Value) -> String {
    let said = &SAID.persona;
    let tone = strip(text(persona, "tone")).trim_end_matches('.');
    let traits = persona["traits"].as_array().into_iter().flatten();
    let traits = traits.filter_map(Value::as_str).map(|one| {
        let is_loyalty = one == said.loyalty["desktop"];
        if is_loyalty {
            &*said.loyalty["web"]
        } else {
            one
        }
    });
    let traits: Vec<_> = traits
        .chain(Some(tone).filter(|tone| !tone.is_empty()))
        .collect();
    let mut lines = Vec::new();
    if !traits.is_empty() {
        lines.push(fill(&said.traits, &[("traits", &traits.join("; "))]));
    }
    let personality = text(persona, "personality");
    let what = strip(personality).trim_end_matches('.');
    if personality == said.desktop || personality == said.web {
        lines.push(said.web.clone());
    } else if !what.is_empty() {
        lines.push(fill(&said.described, &[("what", what)]));
    }
    lines.push(fill(&said.earlier, &[("name", text(persona, "name"))]));
    let address = text(persona, "address");
    if !address.is_empty() {
        let with = [("person", "user"), ("address", address)];
        lines.push(fill(&said.address, &with));
    }
    lines.push(said.last.clone());
    lines.join("\n")
}

impl Asks<'_> {
    /// The whole prompt but for what changes from one request to the next.
    pub fn prompt(&self) -> String {
        let of = |section: &str| &self.values[section];
        let offered: BTreeSet<_> = self.tools.iter().map(|tool| tool.name.as_str()).collect();
        let reply_tokens = of("chat")["reply_tokens"].as_u64().unwrap_or_default();
        let words = tens(reply_tokens).to_string();
        let format = told(&format!("chat-{}", text(of("chat"), "response_format")));
        let format = template(format.trim_end_matches('\n'), &[("words", &words)]);
        let rule = |name: &str, kind: &str| SAID.rules[name][kind].as_str();
        let undo = if offered.contains("spotify_queue") {
            "web"
        } else {
            "web_without_queue"
        };
        let separator = text(of("format"), "thousands_separator");
        let name = text(of("persona"), "name");
        let site_check = if offered.contains("browser_preview") {
            &*SAID.site_check
        } else {
            ""
        };
        let reply_tokens = usize::try_from(reply_tokens).unwrap_or(usize::MAX);
        let sees = if self.sees { "seen_web" } else { "unseen" };
        let with = [
            ("task_rule", rule("task_rule", "web")),
            ("search_rule", rule("search_rule", "web")),
            ("artifact_rule", rule("artifact_rule", "web")),
            ("runtime_host", rule("runtime_host", "web")),
            ("about_rule", rule("about_rule", "web")),
            ("undo_rule", rule("undo_rule", undo)),
            ("site_check", site_check),
            ("guides", work::GUIDES.trim_end()),
            ("reading", work::READING.trim_end()),
            ("tidy", work::TIDY.trim_end()),
            ("together", work::TOGETHER.trim_end()),
            ("cleanup", work::CLEANUP.trim_end()),
            ("tests", work::TESTS.trim_end()),
            ("done", work::DONE.trim_end()),
            ("interactive", work::INTERACTIVE.trim_end()),
            ("identity", &fill(&SAID.persona.name, &[("name", name)])),
            ("persona", &persona(of("persona"))),
            ("version", self.version),
            ("context", &self.window.to_string()),
            ("numbers", &numbers(separator, Channel::Chat)),
            ("format", &for_user(&format)),
            ("pictures_seen", &for_user(&SAID.pictures[sees])),
            ("workspace", &SAID.workspace["web"]),
            ("part_chars", &part(reply_tokens).to_string()),
        ];
        let who = if self.is_owner { "owner" } else { "user" };
        let audience = &SAID.audience;
        let audience = fill(&audience["said"], &[("audience", &audience[who])]);
        let core = for_user(told("core-web"));
        let style = for_user(&format!("{TYPES}{}", told("chat-web")));
        let coding = for_user(told("coding-web"));
        let all = format!("{core}\n{audience}\n\n{style}{coding}");
        let every: BTreeSet<_> = offered.iter().chain(self.elsewhere).copied().collect();
        let mut all = template(&offered_lines(&all, &every), &with);
        let place = [("where", &*SAID.profile["web"]), ("mode", "")];
        all.push_str(&fill(&SAID.profile["said"], &place));
        let addendum = strip(text(of("persona"), "addendum"));
        if !addendum.is_empty() {
            all.push_str(&fill(&SAID.addendum["own"], &[("text", addendum)]));
        }
        all
    }
}
