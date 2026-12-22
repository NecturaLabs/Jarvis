//! Tools that the program around the engine defines itself, beside those of the catalog.
use crate::tools;
use serde_json::{Value, json};
use std::sync::Arc;

/// Notes reach every later chat, so the engine's own checks belong to this name.
const KEPT: &str = "remember";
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
    /// A look-up that may run beside its neighbours in the same answer of the model.
    #[serde(default)]
    pub concurrent: bool,
    /// Its argument `progress` is a line for the user about the work, and never reaches the tool.
    #[serde(default)]
    pub narrated: bool,
    /// The start of a call that the length limit cut can stand alone.
    #[serde(default)]
    pub partial: bool,
    /// It must be the only call of an answer. This is what the model reads otherwise.
    #[serde(default)]
    pub alone: Option<String>,
    /// What it does is all there is to compare, such as turning the computer off. After text from
    /// outside came in it runs only if the user said it or the request did it before.
    #[serde(default)]
    pub by_effect: bool,
    /// It can set a request that is carried out later.
    #[serde(default)]
    pub later: Option<Later>,
}

/// Which calls set such a request, and the argument that holds its words. After text from outside
/// came in at least half of them have to be the user's.
#[derive(Clone, Debug, serde::Deserialize, serde::Serialize)]
#[serde(deny_unknown_fields)]
pub struct Later {
    pub argument: String,
    /// The call has these arguments.
    pub when: serde_json::Map<String, Value>,
}
fn web() -> String {
    "web".into()
}

/// The defined tools, looked up before the catalog. A copy is only another reference.
#[derive(Clone, Debug, Default)]
pub struct Given {
    tools: Arc<Vec<Value>>,
    /// Tools of the catalog that only describe themselves in other words.
    reworded: Arc<Vec<Value>>,
}

impl Given {
    pub fn new(definitions: Vec<(String, Definition)>) -> Result<Self, String> {
        let entries = definitions.into_iter().map(|(name, definition)| {
            let entry = entry(&name, definition);
            entry.map_err(|why| format!("The definition of {name:?} {why}"))
        });
        entries.collect::<Result<_, _>>().map(|entries| Self {
            tools: Arc::new(entries),
            reworded: Arc::default(),
        })
    }
    /// Describe tools of the catalog in other words. All else about them stays.
    pub fn reword(mut self, words: Vec<(String, String)>) -> Result<Self, String> {
        let entries = words.into_iter().map(|(name, words)| {
            if words.trim().is_empty() {
                return Err(format!("The description of {name:?} is empty"));
            }
            let mut tool = tools::lookup(&name)
                .filter(|_| self.defined(&name).is_none() && !OWN.contains(&name.as_str()))
                .cloned()
                .ok_or_else(|| format!("Tool {name:?} cannot be described in other words"))?;
            tool["schema"]["function"]["description"] = json!(words);
            Ok(tool)
        });
        self.reworded = Arc::new(entries.collect::<Result<_, _>>()?);
        Ok(self)
    }
    /// Only a defined tool.
    pub fn defined(&self, name: &str) -> Option<&Value> {
        named(&self.tools, name)
    }
    pub fn lookup(&self, name: &str) -> Option<&Value> {
        self.defined(name)
            .or_else(|| named(&self.reworded, name))
            .or_else(|| tools::lookup(name))
    }
    /// Where the text of a defined tool's result comes from: what the result says itself, or else
    /// the definition. What is no plain word is text from outside.
    pub fn origin<'a>(&'a self, name: &str, result: &'a Value) -> Option<&'a str> {
        let tool = self.defined(name)?;
        let origin = result.get("origin").unwrap_or(&tool["origin"]);
        Some(origin.as_str().filter(|text| word(text)).unwrap_or("web"))
    }
    /// The name of a tool for rules that only help, such as a hint after a search. A tool under a
    /// name of the catalog that acts alike and reads from the same place is that tool in other
    /// words. Any other name of a defined tool means nothing. What a tool may do never goes by this.
    pub fn kind<'a>(&self, name: &'a str) -> &'a str {
        let Some(tool) = self.defined(name) else {
            return name;
        };
        let same = tools::lookup(name).is_some_and(|own| own["effect"] == tool["effect"])
            && tool["origin"] == tools::origin(name);
        if same { name } else { "" }
    }
    /// Whether the text a tool brings comes from outside.
    pub fn outward(&self, name: &str) -> bool {
        let origin = self.defined(name).map(|tool| &tool["origin"]);
        match origin {
            Some(origin) => !matches!(
                origin.as_str(),
                Some("own" | "file" | "shell" | "pc_audio" | "transcript")
            ),
            None => name.starts_with("web_") || name.starts_with("reddit_"),
        }
    }
    /// Whether a tool writes files of the user.
    pub fn writes(&self, name: &str) -> bool {
        let Some(tool) = self.defined(name) else {
            return name == "write_file"
                || tools::document(name)
                || name.starts_with("workspace_") && self.acts(name);
        };
        tool["effect"] == true
            && tool["group"] != "preview"
            && matches!(tool["origin"].as_str(), Some("file" | "shell"))
    }
    /// Whether the definition of a tool says this of it.
    pub fn marked(&self, name: &str, mark: &str) -> bool {
        self.defined(name).is_some_and(|tool| tool[mark] == true)
    }
    /// What the model reads when this call was not the only one of its answer, but has to be.
    pub fn alone(&self, name: &str) -> Option<&str> {
        self.defined(name)?["alone"].as_str()
    }
    /// The words of a request that this call sets for later.
    pub fn later<'a>(&self, name: &str, args: &'a Value) -> Option<&'a str> {
        let later = &self.defined(name)?["later"];
        let when = later["when"].as_object()?;
        if when.iter().any(|(key, value)| args[key] != *value) {
            return None;
        }
        Some(
            args[later["argument"].as_str()?]
                .as_str()
                .unwrap_or_default(),
        )
    }
    /// Whether nothing in the arguments of a tool says what it acts on.
    pub fn targetless(&self, name: &str) -> bool {
        let targets = self.defined(name).map(|tool| &tool["targets"]);
        targets.is_some_and(|names| names.as_array().is_some_and(Vec::is_empty))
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
        let catalog = catalog.map(move |tool| self.lookup(&name(tool)).unwrap_or(tool));
        let more = self
            .tools
            .iter()
            .filter(move |tool| tools::lookup(&name(tool)).is_none());
        catalog.chain(more)
    }
}

fn named<'a>(tools: &'a [Value], name: &str) -> Option<&'a Value> {
    tools
        .iter()
        .find(|tool| tool["schema"]["function"]["name"] == name)
}

pub(crate) fn word(text: &str) -> bool {
    (1..=64).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_lowercase() || b == b'_')
}

fn entry(name: &str, definition: Definition) -> Result<Value, String> {
    if !word(name) || name == KEPT || OWN.contains(&name) {
        return Err("has a name it cannot have".into());
    }
    if !word(&definition.group) || !word(&definition.origin) {
        return Err("needs plain words as group and origin".into());
    }
    if definition.concurrent && definition.effect {
        return Err("changes something, so it cannot run beside others".into());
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
    let later = definition.later.as_ref().map(|later| &later.argument);
    let mut named = definition
        .targets
        .iter()
        .flatten()
        .chain(later)
        .chain(&definition.verbatim);
    if let Some(field) = named.find(|field| {
        !matches!(
            fields[field.as_str()]["type"].as_str(),
            Some("string" | "array" | "object")
        )
    }) {
        return Err(format!("names {field:?}, which holds no text"));
    }
    Ok(
        json!({"schema":schema,"group":definition.group,"effect":definition.effect,
        "targets":definition.targets,"verbatim":definition.verbatim,"origin":definition.origin,
        "concurrent":definition.concurrent,"narrated":definition.narrated,
        "partial":definition.partial,"alone":definition.alone,
        "by_effect":definition.by_effect,"later":definition.later}),
    )
}
