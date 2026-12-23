//! What follows the system prompt and may change with each request: the day, how Jarvis talks, who
//! the user is and what they asked it to remember.

use std::path::Path;

use jarvis_program::words::fill;
use jarvis_settings::voices;
use jarvis_tools_memory::{language_name, notes};
use jiff::civil::Date;
use serde_json::Value;

use crate::said::SAID;

/// The details of the user, in the order they are told.
const DETAILS: [&str; 4] = ["name", "pronouns", "birthday", "about"];

/// The day, which ends the part of the prompt that the model's server keeps for good.
pub fn day(day: Date) -> String {
    format!("\nToday is {}.", day.strftime("%A, %-d %B %Y"))
}

/// How Jarvis speaks of itself in a voice like the one that `[audio]` sets.
pub fn voice(audio: &Value) -> String {
    let voice = voices::find(audio["voice"].as_str().unwrap_or_default(), audio);
    let gender = voice.map(|voice| voice.gender).unwrap_or_default();
    let said = &SAID.voice;
    let (pronouns, forms) = match &*gender {
        "female" => &said.female,
        "male" => &said.male,
        _ => return String::new(),
    };
    let with = [
        ("gender", &*gender),
        ("pronouns", pronouns),
        ("forms", forms),
    ];
    fill(&said.said, &with)
}

/// The code of the language that replies are in. Nothing for English.
pub fn language(file: &Path) -> String {
    jarvis_tools_memory::style(file).language
}

/// The style and the language kept in `file`.
pub fn style(file: &Path) -> String {
    let kept = jarvis_tools_memory::style(file);
    let said = &SAID.notes;
    let mut note = String::new();
    if !kept.style.is_empty() {
        let whose = if kept.heard { "style_heard" } else { "style" };
        note = fill(&said[whose], &[("style", &kept.style)]);
    }
    if !kept.language.is_empty() {
        let language = language_name(&kept.language);
        note.push_str(&fill(&said["language"], &[("language", language)]));
    }
    note
}

/// The same for Jarvis Web, where it is for written replies alone.
pub fn style_for_web(file: &Path) -> String {
    let kept = jarvis_tools_memory::style(file).style;
    if kept.is_empty() {
        return kept;
    }
    fill(&SAID.notes["style_web"], &[("style", &kept)])
}

/// The details in `[owner]`, of the `person` that Jarvis talks to.
pub fn details(owner: &Value, person: &str) -> String {
    let told = |name: &&str| {
        let value = owner[*name].as_str().filter(|value| !value.is_empty())?;
        Some(format!("{name}: {value}"))
    };
    let listed: Vec<_> = DETAILS.iter().filter_map(told).collect();
    if listed.is_empty() {
        return String::new();
    }
    let with = [("person", person), ("listed", &*listed.join("; "))];
    fill(&SAID.notes["details"], &with)
}

/// The notes of the `person` kept in `file`, each with the number it is removed by.
pub fn remembered(file: &Path, person: &str) -> String {
    let notes = notes::marked(file);
    if notes.is_empty() {
        return String::new();
    }
    let said = &SAID.notes;
    let line = |(at, (note, heard)): (usize, &(String, bool))| {
        let mark = if *heard {
            format!("{} ", said["heard_mark"])
        } else {
            String::new()
        };
        format!("{}. {mark}{note}", at + 1)
    };
    let listed: Vec<_> = notes.iter().enumerate().map(line).collect();
    let with = [("person", person), ("listed", &*listed.join("\n"))];
    let note = fill(&said["remembered"], &with);
    if notes.iter().any(|(_, heard)| *heard) {
        return format!("{note}\n{}", said["heard_caution"]);
    }
    note
}
