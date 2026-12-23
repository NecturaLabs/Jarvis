//! Tools that the program around the engine defines itself, beside those of the catalog.
use crate::tools;
use serde_json::{Value, json};
use std::sync::Arc;

/// Notes reach every later chat. Where the engine keeps them (the ability `saves_notes`), its own
/// checks belong to this name.
pub const KEPT: &str = "remember";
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
    /// What the model reads when the length limit cut a call of it, such as how to send it in parts.
    #[serde(default)]
    pub cut: Option<String>,
    /// What it does is all there is to compare, such as turning the computer off. After text from
    /// outside came in it runs only if the user said it or the request did it before.
    #[serde(default)]
    pub by_effect: bool,
    /// The other side compares every call itself with all that the request read, and refuses or runs
    /// it. The engine then neither refuses one for text from outside nor asks for it.
    #[serde(default)]
    pub checked: bool,
    /// Amounts: a number past either end of its range is no mistake, and the other side brings it to
    /// that end.
    #[serde(default)]
    pub clamped: Vec<String>,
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
    /// Tools of the catalog that only describe themselves in other words or take less.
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
    /// Offer tools of the catalog with these schemas, which take no more than the catalog's, and
    /// from the start. All else about them stays, so every rule for them holds.
    pub fn narrow(mut self, schemas: Vec<Value>) -> Result<Self, String> {
        let entries = schemas.into_iter().map(|schema| {
            let function = &schema["function"];
            let name = function["name"].as_str().unwrap_or_default();
            let mut tool = tools::lookup(name)
                .filter(|_| self.lookup_own(name).is_none() && !OWN.contains(&name))
                .filter(|tool| narrower(&tool["schema"]["function"], function))
                .cloned()
                .ok_or_else(|| format!("Tool {name:?} cannot be narrowed like this"))?;
            tool["schema"] = schema;
            tool["group"] = json!("core");
            Ok(tool)
        });
        let entries = entries.collect::<Result<Vec<_>, String>>()?;
        self.reworded = Arc::new([self.reworded.as_slice(), &entries].concat());
        Ok(self)
    }
    /// Only a defined tool.
    pub fn defined(&self, name: &str) -> Option<&Value> {
        named(&self.tools, name)
    }
    pub fn lookup(&self, name: &str) -> Option<&Value> {
        self.lookup_own(name).or_else(|| tools::lookup(name))
    }
    fn lookup_own(&self, name: &str) -> Option<&Value> {
        let reworded = || named(&self.reworded, name);
        self.defined(name).or_else(reworded)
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
    /// Whether the arguments of a call fit but for amounts past the end of their range.
    pub fn amounts_fit(&self, name: &str, args: &Value) -> bool {
        let Some(tool) = self.defined(name) else {
            return false;
        };
        let amounts = tool["clamped"].as_array().into_iter().flatten();
        let mut parameters = tool["schema"]["function"]["parameters"].clone();
        let mut some = false;
        for field in amounts.filter_map(Value::as_str) {
            if let Some(field) = parameters["properties"][field].as_object_mut() {
                field.remove("minimum");
                field.remove("maximum");
                some = true;
            }
        }
        some && tools::valid(&parameters, args)
    }
    /// What the model reads when this call was not the only one of its answer, but has to be.
    pub fn alone(&self, name: &str) -> Option<&str> {
        self.defined(name)?["alone"].as_str()
    }
    /// What the model reads when a call of it was cut.
    pub fn cut(&self, name: &str) -> Option<&str> {
        self.defined(name)?["cut"].as_str()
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
    /// Whether nothing in the arguments of a tool can say what it acts on.
    pub fn targetless(&self, name: &str) -> bool {
        self.defined(name)
            .is_some_and(|tool| !tools::targeted(tool))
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

/// Whether each argument and value of one function is one of the other's.
fn narrower(whole: &Value, less: &Value) -> bool {
    let known = &whole["parameters"]["properties"];
    let fields = less["parameters"]["properties"].as_object();
    less["description"].is_string()
        && tools::checkable(&less["parameters"])
        && less["parameters"]["required"] == whole["parameters"]["required"]
        && less["parameters"]["additionalProperties"] == whole["parameters"]["additionalProperties"]
        && fields.into_iter().flatten().all(|(name, field)| {
            let (Some(mut whole), mut field) = (known.get(name).cloned(), field.clone()) else {
                return false;
            };
            let values = (field["enum"].take(), whole["enum"].take());
            let fewer = match (&values.0, &values.1) {
                (Value::Array(less), Value::Array(all)) => less.iter().all(|v| all.contains(v)),
                (less, all) => less == all,
            };
            fewer && field == whole
        })
}

pub(crate) fn word(text: &str) -> bool {
    (1..=64).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_lowercase() || b == b'_')
}

fn entry(name: &str, definition: Definition) -> Result<Value, String> {
    if !word(name) || OWN.contains(&name) {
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
    let mut amounts = definition.clamped.iter();
    if let Some(field) = amounts.find(|field| {
        !matches!(
            fields[field.as_str()]["type"].as_str(),
            Some("number" | "integer")
        )
    }) {
        return Err(format!("names {field:?} as an amount, which is no number"));
    }
    Ok(
        json!({"schema":schema,"clamped":definition.clamped,"group":definition.group,"effect":definition.effect,
        "targets":definition.targets,"verbatim":definition.verbatim,"origin":definition.origin,
        "concurrent":definition.concurrent,"narrated":definition.narrated,
        "partial":definition.partial,"alone":definition.alone,"cut":definition.cut,
        "checked":definition.checked,
        "by_effect":definition.by_effect,"later":definition.later}),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_narrowed_tool_takes_less_and_stays_the_catalogs() {
        let schema = |edit: &dyn Fn(&mut Value)| {
            let mut schema = tools::lookup("spotify_play").unwrap()["schema"].clone();
            edit(&mut schema["function"]);
            Given::default().narrow(vec![schema])
        };
        let given = schema(&|function| {
            let fields = &mut function["parameters"]["properties"];
            fields.as_object_mut().unwrap().remove("mine");
            fields["kind"]["enum"] = json!(["track"]);
        })
        .unwrap();
        let (tool, whole) = (
            given.lookup("spotify_play").unwrap(),
            tools::lookup("spotify_play").unwrap(),
        );
        assert!(given.defined("spotify_play").is_none());
        assert_eq!(tool["group"], "core");
        assert_eq!(tool["effect"], whole["effect"]);
        assert_ne!(tool["schema"], whole["schema"]);

        let wider: [&dyn Fn(&mut Value); 6] = [
            &|f| f["parameters"]["properties"]["new"] = json!({"type":"string"}),
            &|f| f["parameters"]["properties"]["kind"]["enum"] = json!(["track", "podcast"]),
            &|f| f["parameters"]["properties"]["kind"] = json!({"type":"string"}),
            &|f| f["parameters"]["properties"]["query"] = json!({"type":"integer"}),
            &|f| f["parameters"]["required"] = json!([]),
            &|f| f["name"] = json!("play_music"),
        ];
        for (at, edit) in wider.iter().enumerate() {
            assert!(schema(edit).is_err(), "{at}");
        }
    }
}
