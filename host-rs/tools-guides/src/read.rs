//! `read_skill`: the text of one guide, as the model reads it.

use std::collections::HashMap;

use jarvis_tools_web::text::inert_chars;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{
    Kind,
    facts::{FACTS, say},
    parts::bounds,
    text::length,
};

#[derive(Deserialize)]
pub struct Args {
    #[serde(default = "one")]
    part: usize,
}

fn one() -> usize {
    1
}

/// The guide that was asked for, as it was read when Jarvis started, and what the caller fills in.
#[derive(Deserialize)]
pub struct Setting {
    /// Nothing when none of that name is offered.
    guide: Option<Asked>,
    /// What stands for each `{name}` in a guide of Jarvis's own.
    values: Option<HashMap<String, String>>,
    /// The tools the model has. Without them no line is left out.
    offered: Option<Vec<String>>,
    /// The room of one result. Without it a guide is one part.
    room: Option<usize>,
}

#[derive(Deserialize)]
struct Asked {
    name: String,
    body: String,
    kind: Kind,
}

pub fn read(args: &Args, setting: &Setting) -> Result<Value, String> {
    let guide = setting.guide.as_ref();
    let guide = guide.ok_or_else(|| say("read", "unknown", &[]))?;
    let text = match guide.kind {
        Kind::Shipped => shipped(&guide.body, setting),
        Kind::Own | Kind::Plugin => guide.body.clone(),
    };
    let limits = &FACTS.limits.part;
    let is_plugin = guide.kind == Kind::Plugin;
    let caveat = FACTS.caveats.get(&guide.name).filter(|_| is_plugin);
    let caveat = caveat.map(String::as_str).unwrap_or_default();
    let parts = match setting.room {
        None => std::iter::once(0..text.len()).collect(),
        Some(room) => {
            let mut used = limits.note;
            if is_plugin {
                let frame = framed(&guide.name, "", "", false);
                used += limits.wrapper + inert_chars(&frame) + length(caveat) + 1;
            }
            let room = room.saturating_sub(used).max(limits.least);
            bounds(&text, room, room)
        }
    };
    let count = parts.len().to_string();
    let part = args.part.checked_sub(1).and_then(|at| parts.get(at));
    let Some(part) = part else {
        let with = [("name", guide.name.as_str()), ("count", &count)];
        return Err(say("read", "parts", &with));
    };
    let mut note = String::new();
    if parts.len() > 1 {
        let next = (args.part + 1).to_string();
        let more = if args.part < parts.len() {
            say("read", "more", &[("next", &next)])
        } else {
            String::new()
        };
        let with = [
            ("part", args.part.to_string()),
            ("count", count),
            ("more", more),
        ];
        let with = with.each_ref().map(|(name, value)| (*name, value.as_str()));
        note = say("read", "part", &with);
    }
    let text = &text[part.clone()];
    if !is_plugin {
        return Ok(json!({"text": text, "note": note, "origin": "tool_status"}));
    }
    // What others wrote never counts as the user's word. Jarvis's own words about it stand outside of it.
    let words: Vec<&str> = [caveat, &note]
        .into_iter()
        .filter(|word| !word.is_empty())
        .collect();
    Ok(json!({
        "text": framed(&guide.name, text, "", false),
        "note": words.join("\n"),
        "origin": "plugin_skill",
    }))
}

/// A plugin's text between the lines that say whose it is. `argument` is the user's own line for the guide.
/// With `caveat`, Jarvis's word on the guide stands before the text.
pub fn framed(name: &str, body: &str, argument: &str, caveat: bool) -> String {
    let plugin = name.split(':').next().unwrap_or_default();
    let mut text = say("read", "guidance", &[("plugin", plugin)]);
    if let Some(words) = FACTS.caveats.get(name).filter(|_| caveat) {
        text = text + "\n" + words;
    }
    if !argument.is_empty() {
        let with = [("name", name), ("argument", argument)];
        text = text + "\n" + &say("read", "active", &with);
    }
    let closing = say("read", "closing", &[("plugin", plugin)]);
    format!("{text}\n\n{body}\n{closing}\n")
}

/// A guide of Jarvis's own, for the tools that are offered and with its places filled in.
fn shipped(body: &str, setting: &Setting) -> String {
    let offered = setting.offered.as_ref();
    let body = offered.map_or_else(|| body.to_owned(), |offered| offered_lines(body, offered));
    let Some(values) = &setting.values else {
        return body;
    };
    let mut text = String::new();
    for letter in filled(&body, values).chars() {
        // Two empty lines are one.
        if letter != '\n' || !text.ends_with("\n\n") {
            text.push(letter);
        }
    }
    text.truncate(text.trim_end_matches('\n').len());
    text + "\n"
}

fn filled(body: &str, values: &HashMap<String, String>) -> String {
    let mut text = String::new();
    let mut rest = body;
    while let Some(at) = rest.find('{') {
        let (before, place) = rest.split_at(at);
        text.push_str(before);
        let name = place[1..].split('}').next().unwrap_or_default();
        let whole = name.len() + 2;
        let is_name = !name.is_empty()
            && place.len() >= whole
            && name
                .bytes()
                .all(|byte| byte.is_ascii_lowercase() || byte == b'_');
        let taken = if is_name { whole } else { 1 };
        text.push_str(
            values
                .get(name)
                .filter(|_| is_name)
                .map_or(&place[..taken], |value| value),
        );
        rest = &place[taken..];
    }
    text + rest
}

/// Without the points that name a tool the model lacks. Such a point begins with `- [[tool,other]] `, and
/// its indented lines go with it.
fn offered_lines(body: &str, offered: &[String]) -> String {
    let mut kept = Vec::new();
    let mut is_dropped = false;
    for line in body.split('\n') {
        if is_dropped && line.starts_with("  ") {
            continue;
        }
        let marked = line
            .strip_prefix("- [[")
            .and_then(|rest| rest.split_once("]] "));
        let marked = marked.filter(|(tools, _)| {
            !tools.is_empty()
                && tools
                    .bytes()
                    .all(|byte| byte.is_ascii_lowercase() || matches!(byte, b'_' | b','))
        });
        is_dropped = marked.is_some_and(|(tools, _)| {
            !tools
                .split(',')
                .all(|tool| offered.iter().any(|one| one == tool))
        });
        if !is_dropped {
            kept.push(marked.map_or_else(|| line.to_owned(), |(_, rest)| format!("- {rest}")));
        }
    }
    kept.join("\n")
}
