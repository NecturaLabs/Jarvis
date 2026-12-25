//! The tools as Jarvis Web words them, and as the engine of its chats takes them.

use std::sync::LazyLock;

use jarvis_program::python::holds;
use regex::Regex;
use serde_json::{Map, Value, json};

use crate::{
    contract::{INDEX, elsewhere},
    operation::Operation,
    reading::{Given, filled},
};

impl Operation {
    /// The tool in the web's words: another description, other arguments, and "the user" where others
    /// have "the owner".
    #[must_use]
    pub fn for_web(mut self) -> Self {
        let raw = self
            .web
            .map(|web| Value::Object(web.clone()))
            .unwrap_or_default();
        let web = filled(&raw, &Given::new());
        let web = web
            .ok()
            .flatten()
            .expect("the web's words have no open place");
        let more = web["more"].as_str().unwrap_or_default();
        let described = web["description"].as_str().unwrap_or(&self.description);
        self.description = of_user(&format!("{described}{more}"));
        for (list, name) in [
            (&mut self.verbatim, "verbatim"),
            (&mut self.hashed, "hashed"),
        ] {
            let added = web[name]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str);
            list.extend(added.map(str::to_owned));
        }
        self.concurrent = web["concurrent"].as_bool().unwrap_or(self.concurrent);
        let Some(properties) = self
            .parameters
            .get_mut("properties")
            .and_then(Value::as_object_mut)
        else {
            return self;
        };
        for (name, change) in web["properties"].as_object().into_iter().flatten() {
            let Value::Object(change) = change else {
                properties.shift_remove(name);
                continue;
            };
            let spec = properties.entry(name).or_insert_with(|| Map::new().into());
            if let Value::Object(spec) = spec {
                spec.extend(change.clone());
            }
        }
        for (name, spec) in properties {
            let Value::Object(spec) = spec else {
                continue;
            };
            if let Some(words) = web["arguments"].get(name).filter(|words| holds(words)) {
                spec.insert("description".into(), words.clone());
            } else if web["brief"] == true {
                spec.shift_remove("description");
            } else if let Some(Value::String(words)) = spec.get_mut("description") {
                *words = of_user(words);
            }
        }
        self
    }
}

/// A tool's words for a chat whose user need not be the owner.
fn of_user(words: &str) -> String {
    let words = words.replace("the owner", "the user");
    words.replace("The owner", "The user")
}

/// What the engine must know of the tools that it asks the server to run, and of its own.
pub fn catalogue(tools: &[Operation]) -> Value {
    let web = &INDEX.web;
    let is_there = |name: &str| tools.iter().any(|tool| tool.name == name);
    let asked = tools
        .iter()
        .filter(|tool| !web.engine_has.contains(&tool.name));
    let worded = web.takes_words_of.iter();
    let worded = worded.filter_map(|name| tools.iter().find(|tool| tool.name == *name));
    let worded = worded.map(|tool| (tool.name.clone(), Value::from(tool.description.as_str())));
    let without = web.engine_calls.iter().filter(|(name, _)| !is_there(name));
    let without = without.filter_map(|(_, own)| Some((own.as_str()?.to_owned(), true.into())));
    json!({
        "tools": asked.map(definition).collect::<Vec<_>>(),
        "described": worded.collect::<Map<_, _>>(),
        "without": without.collect::<Map<_, _>>(),
    })
}

/// The engine's own tools that stand in the place of `tools`, by its names.
pub fn of_engine(tools: &[Operation]) -> Vec<&'static str> {
    let calls = INDEX.web.engine_calls.iter();
    let calls = calls.filter(|(name, _)| tools.iter().any(|tool| tool.name == **name));
    calls.filter_map(|(_, own)| own.as_str()).collect()
}

/// One tool under the name that the engine has for it.
fn definition(tool: &Operation) -> Value {
    static OTHER_NAMES: LazyLock<Vec<(Regex, String)>> = LazyLock::new(|| {
        let renamed = INDEX.web.renamed.iter();
        let renamed = renamed.map(|(name, given)| {
            let sent_to = Regex::new(&format!(r"\b{name}( for )")).expect("a tool's name");
            (sent_to, format!("{given}$1"))
        });
        renamed.collect()
    });
    let mut description = tool.description.clone();
    for (name, given) in &*OTHER_NAMES {
        description = name.replace_all(&description, given).into_owned();
    }
    let name = INDEX.web.renamed.get(&tool.name).unwrap_or(&tool.name);
    let group = match tool.name.starts_with("browser_") {
        true => "preview",
        false => "core",
    };
    json!({
        "schema": {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": tool.parameters,
            },
        },
        "group": group,
        "effect": tool.side_effect,
        "targets": sorted(tool.target_arguments()),
        "verbatim": sorted(tool.verbatim.iter().map(String::as_str).collect()),
        "origin": origin(&tool.name),
        "concurrent": tool.concurrent,
        "checked": is_contained(&tool.name),
    })
}

fn sorted(mut names: Vec<&str>) -> Vec<&str> {
    names.sort_unstable();
    names.dedup();
    names
}

fn is_listed(tool: &str, list: &str) -> bool {
    let list = elsewhere(list).and_then(Value::as_array);
    list.is_some_and(|names| names.iter().any(|name| name == tool))
}

/// Whether all that a tool changes is the user's own workspace, whoever named it. The server checks it alone.
fn is_contained(tool: &str) -> bool {
    is_listed(tool, "choices.web_writers") || is_listed(tool, "choices.web_contained")
}

/// Where a tool's results come from, unless the result itself says otherwise.
fn origin(tool: &str) -> &'static str {
    if is_listed(tool, "choices.web_writers") {
        return "file"; // The engine counts it among the changes of the workspace.
    }
    let origins = &INDEX.web.origins;
    let area = tool.split('_').next().unwrap_or(tool);
    let known = origins.get(tool).or_else(|| origins.get(area));
    known.map_or("web", String::as_str)
}
