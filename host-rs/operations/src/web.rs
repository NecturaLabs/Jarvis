//! The tools as Jarvis Web words them, and as the engine of its chats takes them.

use jarvis_program::python::holds;
use serde_json::{Map, Value, json};

use crate::{
    contract::{INDEX, Merged, elsewhere},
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
    let is_merged = |name: &String| web.merged.values().any(|one| one.of.contains(name));
    let asked = tools
        .iter()
        .filter(|tool| !web.engine_has.contains(&tool.name) && !is_merged(&tool.name));
    let merged = web.merged.iter();
    let merged = merged.filter_map(|(name, one)| merged_definition(name, one, tools));
    let worded = web.takes_words_of.iter();
    let worded = worded.filter_map(|name| tools.iter().find(|tool| tool.name == *name));
    let worded = worded.map(|tool| (tool.name.clone(), Value::from(tool.description.as_str())));
    let without = web.engine_calls.iter().filter(|(name, _)| !is_there(name));
    let without = without.filter_map(|(_, own)| Some((own.as_str()?.to_owned(), true.into())));
    json!({
        "tools": asked.map(definition).chain(merged).collect::<Vec<_>>(),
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

/// Several tools that the model calls by one name: which of them is meant is in its arguments.
fn merged_definition(name: &str, one: &Merged, tools: &[Operation]) -> Option<Value> {
    let of: Vec<_> = tools
        .iter()
        .filter(|tool| one.of.contains(&tool.name))
        .collect();
    let first = of.first()?;
    let parameters = filled(&one.parameters, &Given::new()).ok().flatten()?;
    Some(json!({
        "schema": {
            "type": "function",
            "function": {"name": name, "description": one.description, "parameters": parameters},
        },
        "group": group(name),
        "effect": of.iter().any(|tool| tool.side_effect),
        "targets": one.targets,
        "verbatim": [],
        "origin": origin(&first.name),
        "concurrent": false,
        "checked": false,
    }))
}

/// The tool that a call of the engine means, with its arguments.
pub fn meant(name: &str, args: &Value) -> (String, Value) {
    if !INDEX.web.merged.contains_key(name) {
        return (name.to_owned(), args.clone());
    }
    let forgets = args["action"] == "forget";
    let takes: &[(&str, &str)] = match (args["kind"] == "fact", forgets) {
        (true, true) => &[("id", "id")],
        (true, false) => &[
            ("text", "text"),
            ("id", "replaces"),
            ("topics", "topics"),
            ("separate", "separate"),
        ],
        (false, true) => &[("id", "remove")],
        (false, false) => &[("text", "note"), ("id", "remove")],
    };
    let tool = match (args["kind"] == "fact", forgets) {
        (true, true) => "memory_forget",
        (true, false) => "memory_save",
        (false, _) => "remember",
    };
    let given = takes.iter().filter_map(|(from, to)| {
        let value = args.get(*from).filter(|value| !value.is_null())?;
        Some(((*to).to_owned(), value.clone()))
    });
    (tool.to_owned(), Value::Object(given.collect()))
}

/// The group that the model has to load before a tool, by its name or what comes before its first `_`.
fn group(tool: &str) -> &'static str {
    let groups = &INDEX.web.groups;
    let area = tool.split('_').next().unwrap_or(tool);
    let known = groups.get(tool).or_else(|| groups.get(area));
    known.map_or("core", String::as_str)
}

/// One tool as the engine takes it.
fn definition(tool: &Operation) -> Value {
    json!({
        "schema": {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": tool.parameters,
            },
        },
        "group": group(&tool.name),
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
