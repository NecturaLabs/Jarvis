//! Tools that the program around the engine defines itself, beside those of the catalog.
use crate::tools;
use serde_json::{Value, json};
use std::sync::Arc;

/// The engine answers these itself, so nobody else can define them.
pub const OWN: [&str; 3] = ["no_action", "todo_write", "use_tools"];

/// One tool, with the fields of an entry of the catalog.
#[derive(Clone, Debug, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Definition {
    /// The tool as the model reads it. It is handed on unchanged.
    pub schema: Value,
    /// `core`, or the group the model has to load first.
    pub group: String,
    /// It changes something, so the user is asked and a restart never repeats it.
    pub effect: bool,
    /// The arguments that say what a call acts on. Without it, every free text.
    #[serde(default)]
    pub targets: Option<Vec<String>>,
    /// Arguments that are the work itself, such as what a file holds.
    #[serde(default)]
    pub verbatim: Vec<String>,
    /// Where its results come from. `own` is text of Jarvis itself, `file` and `shell` that of
    /// the user's files and commands. Anything else is text from outside.
    #[serde(default = "web")]
    pub origin: String,
}
fn web() -> String {
    "web".into()
}

/// The defined tools, looked up before the catalog. A copy is only another reference.
#[derive(Clone, Debug, Default)]
pub struct Given(Arc<Vec<Value>>);

impl Given {
    pub fn new(definitions: Vec<(String, Definition)>) -> Result<Self, String> {
        let entries = definitions.into_iter().map(|(name, definition)| {
            let entry = entry(&name, definition);
            entry.map_err(|why| format!("The definition of {name:?} {why}"))
        });
        entries
            .collect::<Result<_, _>>()
            .map(|entries| Self(Arc::new(entries)))
    }
    /// Only a defined tool.
    pub fn defined(&self, name: &str) -> Option<&Value> {
        self.0
            .iter()
            .find(|tool| tool["schema"]["function"]["name"] == name)
    }
    pub fn lookup(&self, name: &str) -> Option<&Value> {
        self.defined(name).or_else(|| tools::lookup(name))
    }
    /// Whether a tool changes something.
    pub fn acts(&self, name: &str) -> bool {
        self.lookup(name).is_some_and(|tool| tool["effect"] == true)
    }
    /// The catalog with the defined tools in place of those they replace, then the rest of them.
    pub fn all(&self) -> impl Iterator<Item = &Value> {
        let name = |tool: &Value| {
            tool["schema"]["function"]["name"]
                .as_str()
                .unwrap_or_default()
                .to_owned()
        };
        let catalog = tools::CATALOG["tools"].as_array().into_iter().flatten();
        let catalog = catalog.map(move |tool| self.defined(&name(tool)).unwrap_or(tool));
        let more = self
            .0
            .iter()
            .filter(move |tool| tools::lookup(&name(tool)).is_none());
        catalog.chain(more)
    }
}

fn entry(name: &str, definition: Definition) -> Result<Value, String> {
    let word = |text: &str| {
        (1..=64).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_lowercase() || b == b'_')
    };
    if !word(name) || OWN.contains(&name) {
        return Err("has a name it cannot have".into());
    }
    if !word(&definition.group) || !word(&definition.origin) {
        return Err("needs plain words as group and origin".into());
    }
    let schema = &definition.schema;
    let function = &schema["function"];
    if schema["type"] != "function"
        || function["name"] != name
        || !function["description"].is_string()
        || function["parameters"]["type"] != "object"
        || !tools::checkable(&function["parameters"])
    {
        return Err("has a schema that cannot be checked".into());
    }
    let fields = &function["parameters"]["properties"];
    let mut named = definition
        .targets
        .iter()
        .flatten()
        .chain(&definition.verbatim);
    if let Some(field) = named.find(|field| fields[field.as_str()]["type"] != "string") {
        return Err(format!("names {field:?}, which is no text argument"));
    }
    Ok(
        json!({"schema":schema,"group":definition.group,"effect":definition.effect,
        "targets":definition.targets,"verbatim":definition.verbatim,"origin":definition.origin}),
    )
}
