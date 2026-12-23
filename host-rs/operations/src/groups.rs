//! The groups of tools: what each is for, and which of its tools are there.

use serde_json::Value;

use crate::{
    contract::{FILES, File},
    operation::Operation,
};

/// The tools of this group are offered from the start.
const CORE: &str = "core";

/// A group with those of its tools that are offered.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Group {
    pub name: &'static str,
    /// What its tools are for, which names no tool that is not there.
    pub summary: String,
    pub tools: Vec<String>,
}

/// The groups of `tools` but the core, in the order of the first tool of each.
pub fn groups(tools: &[Operation]) -> Vec<Group> {
    let mut groups: Vec<(&str, &File, Vec<String>)> = Vec::new();
    for tool in tools {
        let Some((name, file)) = group_of(&tool.name).filter(|(name, _)| *name != CORE) else {
            continue;
        };
        match groups.iter_mut().find(|(known, ..)| *known == name) {
            Some((.., tools)) => tools.push(tool.name.clone()),
            None => groups.push((name, file, vec![tool.name.clone()])),
        }
    }
    let group = |(name, file, tools): (_, &File, Vec<String>)| Group {
        name,
        summary: summary(file, &tools),
        tools,
    };
    groups.into_iter().map(group).collect()
}

/// The names of the core's tools among `tools`, which every request is offered.
pub fn core(tools: &[Operation]) -> impl Iterator<Item = &str> {
    let names = tools.iter().map(|tool| tool.name.as_str());
    names.filter(|name| group_of(name).is_some_and(|(group, _)| group == CORE))
}

fn group_of(tool: &str) -> Option<(&'static str, &'static File)> {
    let has = |file: &File| {
        let mut names = file.operations.keys();
        file.summary.is_some() && names.any(|name| name.split('@').next() == Some(tool))
    };
    let found = FILES.iter().find(|(_, file)| has(file));
    found.map(|(name, file)| (*name, file))
}

fn summary(file: &File, tools: &[String]) -> String {
    let lead = file.summary.clone().unwrap_or_default();
    if file.parts.is_empty() {
        return lead;
    }
    let is_there = |tool: &Value| tools.iter().any(|one| tool == one);
    let some = |needs: &Value| {
        needs
            .as_array()
            .is_some_and(|needs| needs.iter().any(is_there))
    };
    let parts = file.parts.iter().filter(|(_, needs)| some(needs));
    let parts: Vec<_> = parts.map(|(phrase, _)| phrase.as_str()).collect();
    let listed = match parts.split_last() {
        Some((last, before)) if !before.is_empty() => format!("{} and {last}", before.join(", ")),
        _ => parts.concat(),
    };
    format!("{lead}: {listed}.")
}
