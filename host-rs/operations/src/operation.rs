//! One tool as the model gets it.

use jarvis_program::python::text_of;
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::{
    contract::{Defined, INDEX},
    reading::{Given, fields},
};

/// What a definition says of a tool that is not among the fields of [`Operation`].
const OTHER: [&str; 3] = ["summary", "web", "offered"];

/// A tool, and how a call of it is treated. `packages/jarvis/src/jarvis/operations.py` says more of each
/// field.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
#[expect(clippy::struct_excessive_bools, reason = "the contract has them so")]
pub struct Operation {
    /// The name the model knows it by.
    #[serde(skip)]
    pub name: String,
    pub description: String,
    /// The JSON schema of its arguments.
    pub parameters: Value,
    /// Whether it changes something.
    #[serde(default = "yes")]
    pub side_effect: bool,
    /// Whether it finds what a request names before it runs.
    #[serde(default)]
    pub prepares: bool,
    /// The arguments that say what a call acts on, where not every free text does.
    #[serde(default)]
    pub targets: Option<Vec<String>>,
    /// Amounts: one past an end of its range is brought to that end.
    #[serde(default)]
    pub clamped: Vec<String>,
    /// Arguments of which the audit log keeps a digest alone.
    #[serde(default)]
    pub hashed: Vec<String>,
    /// Texts that stay exactly as they were written.
    #[serde(default)]
    pub verbatim: Vec<String>,
    #[serde(default = "yes")]
    pub audit_text: bool,
    #[serde(default)]
    pub concurrent: bool,
    #[serde(default)]
    pub contained: bool,
    #[serde(default)]
    pub sends_out: bool,
    #[serde(default)]
    pub slow: bool,
    /// Whether the model may say aloud what it does meanwhile.
    #[serde(default)]
    pub narrated: bool,
    /// Whether a call may ask for a thorough look-up.
    #[serde(default)]
    pub deepens: bool,
    /// Said with its first result in a conversation.
    #[serde(default)]
    pub first_note: String,
    #[serde(default)]
    pub in_parts: String,
    /// Whether a call that the length of an answer cut runs on the part that arrived whole.
    #[serde(default)]
    pub runs_cut: bool,
    #[serde(skip)]
    summary: Option<&'static str>,
    #[serde(skip)]
    pub(crate) web: Option<&'static Map<String, Value>>,
}

fn yes() -> bool {
    true
}

impl Operation {
    /// The tool that `defined` says, with `given` in its open places. An error names the one that lacks.
    pub(crate) fn of(defined: &Defined, given: &Given) -> Result<Self, String> {
        let known = defined
            .raw
            .iter()
            .filter(|(name, _)| !OTHER.contains(&name.as_str()));
        let made = fields(known, given)?;
        let mut made: Self =
            serde_json::from_value(made.into()).map_err(|error| error.to_string())?;
        made.name = defined.tool().to_owned();
        made.summary = defined.raw.get("summary").and_then(Value::as_str);
        made.web = defined.raw.get("web").and_then(Value::as_object);
        Ok(made)
    }

    /// The arguments it takes, each with its schema, in order.
    pub fn arguments(&self) -> impl Iterator<Item = (&String, &Value)> {
        self.parameters["properties"]
            .as_object()
            .into_iter()
            .flatten()
    }

    pub(crate) fn argument(&self, name: &str) -> Option<&Value> {
        self.parameters["properties"].get(name)
    }

    /// The agent's own arguments that a call may have. The tool never gets them.
    pub fn agent_arguments(&self) -> impl Iterator<Item = &'static str> {
        let (deepens, narrated) = (self.deepens, self.narrated);
        let offered = [("depth", deepens), ("progress", narrated)];
        offered
            .into_iter()
            .filter(|(_, offered)| *offered)
            .map(|(name, _)| name)
    }

    /// The tool as a model server takes it, with the agent's own arguments last.
    pub fn schema(&self) -> Value {
        let mut parameters = self.parameters.clone();
        for name in self.agent_arguments() {
            let argument = crate::reading::filled(&INDEX.agent_arguments[name], &Given::new());
            parameters["properties"][name] = argument.ok().flatten().unwrap_or_default();
        }
        json!({
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": parameters,
            },
        })
    }

    /// The arguments whose values must be the user's own once outside text is in a request.
    pub fn target_arguments(&self) -> Vec<&str> {
        if let Some(targets) = &self.targets {
            return targets.iter().map(String::as_str).collect();
        }
        let is_target = |(name, spec): &(&String, &Value)| {
            spec["type"] == "string" && spec.get("enum").is_none() && !self.verbatim.contains(name)
        };
        self.arguments()
            .filter(is_target)
            .map(|(name, _)| name.as_str())
            .collect()
    }

    /// What a call does in a few words, for checked arguments. Nothing where that has to be worked out,
    /// which is up to the code that runs the tool.
    pub fn summary(&self, args: &Map<String, Value>) -> Option<String> {
        let mut rest = self.summary?;
        let mut said = String::new();
        while let Some((before, place)) = rest.split_once('{') {
            said.push_str(before);
            let (place, after) = place.split_once('}').unwrap_or((place, ""));
            let (name, or) = place.split_once('|').unwrap_or((place, ""));
            said.push_str(&args.get(name).map_or_else(|| or.to_owned(), text_of));
            rest = after;
        }
        Some(said + rest)
    }
}
