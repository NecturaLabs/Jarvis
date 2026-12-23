//! Every tool the model can be offered here, with its setting: `jarvisctl tools`.

use std::collections::BTreeMap;

use jarvis_operations::{Ask, Channel, There, always_offered, offered, pc};
use jarvis_services::Place;
use serde_json::{Map, Value, json};

use crate::{
    agent,
    change::{self, Call},
    door::{Answer, noted},
    line::{Asked, LINE},
    shown::said,
    status::Settings,
};

/// Each way a channel's tools are offered: the voice, the chat, and the chat in coding mode.
const VIEWS: [(Channel, bool); 3] = [
    (Channel::Voice, false),
    (Channel::Chat, false),
    (Channel::Chat, true),
];

/// One tool. Every one ships switched on.
pub struct Tool {
    pub name: String,
    /// What the model is told that it does.
    description: String,
    pub is_on: bool,
}

/// Whether a tool is switched on under these settings.
pub fn is_on(values: &Map<String, Value>, name: &str) -> bool {
    values["boundaries"]["classes"][name] != "deny"
}

pub fn label(is_on: bool) -> &'static str {
    if is_on { "on" } else { "off" }
}

/// The word that the settings have for it.
pub fn class(is_on: bool) -> &'static str {
    if is_on { "safe" } else { "deny" }
}

impl Tool {
    /// The first sentence of what it does, or as much of it as a line has room for.
    fn summary(&self) -> String {
        let most = LINE.shown.tool_characters;
        let first = self.description.split(". ").next().unwrap_or_default();
        let first = first.trim_end_matches('.');
        if first.chars().count() <= most {
            return first.to_owned();
        }
        let start: String = first.chars().take(most - 1).collect();
        format!("{}…", start.trim_end())
    }

    /// What an agent reads of it.
    pub fn told(&self) -> Value {
        json!({
            "name": self.name,
            "setting": label(self.is_on),
            "state": class(self.is_on),
            "shipped": class(true),
            "changed": !self.is_on,
            "description": self.description,
        })
    }
}

/// Every tool by its name, but for how Jarvis answers, which nobody can switch off, and
/// what is wrong with Jarvis's own folder, whose tools are missing then.
fn all(values: &Map<String, Value>, place: &Place) -> Option<(Vec<Tool>, Option<String>)> {
    let boundary = pc::boundary(values, place, false)?;
    let mut there = There::of_pc(values, place, &boundary)?;
    // The voice can be changed whether the service runs or not.
    there.voice.speaks = true;
    let mut all = BTreeMap::new();
    for (channel, coding) in VIEWS {
        for tool in offered(&Ask::of_channel(channel, coding, values, &there)).ok()? {
            if !always_offered(&tool.name) {
                all.entry(tool.name).or_insert(tool.description);
            }
        }
    }
    let tool = |(name, description): (String, String)| Tool {
        is_on: is_on(values, &name),
        name,
        description,
    };
    let note = boundary.workspace.is_none();
    let note = note.then(|| said("workspace_unused", &[]));
    Some((all.into_iter().map(tool).collect(), note))
}

/// What `jarvisctl tools` answers, or `None` for Python.
pub fn answer(asked: &Asked, agent: bool, mut settings: Settings, place: &Place) -> Option<Answer> {
    let (name, setting) = (asked.value("name"), asked.value("setting"));
    let call = |settings: &Settings| Call::new(asked, agent, &settings.notes, place);
    let answer = if name.is_some() && setting.is_none() {
        change::tool_how(call(&settings)?)
    } else {
        let (all, note) = all(&settings.values, place)?;
        settings.notes.extend(note);
        match (name, setting) {
            (Some(name), Some(setting)) => {
                change::tool(call(&settings)?, name, setting, all, &settings.values)?
            }
            _ => Answer::Said(listed(&all, agent, &settings.notes), 0),
        }
    };
    Some(noted(settings.notes, answer, agent))
}

/// The whole list, for people or for an agent.
fn listed(all: &[Tool], for_agent: bool, notes: &[String]) -> String {
    if for_agent {
        let tools: Vec<_> = all.iter().map(Tool::told).collect();
        let fields = Map::from_iter([("tools".to_owned(), tools.into())]);
        return agent::told("tools", fields, notes, 0);
    }
    let shown = |tool: &Tool| match tool.is_on {
        true => label(true).to_owned(),
        false => said("tool_changed", &[("label", label(false))]),
    };
    let wide = |of: fn(&Tool) -> usize| all.iter().map(of).max().unwrap_or(0);
    let name_wide = wide(|tool| tool.name.chars().count());
    let label_wide = wide(|tool| label(tool.is_on).len()) + 2;
    let mut lines = String::new();
    for tool in all {
        let about = [
            ("name", &*format!("{:<name_wide$}", tool.name)),
            ("label", &*format!("{:<label_wide$}", shown(tool))),
            ("summary", &*tool.summary()),
        ];
        lines += &said("tool_listed", &about);
        lines.push('\n');
    }
    lines + &said("tools_note", &[]) + "\n"
}
