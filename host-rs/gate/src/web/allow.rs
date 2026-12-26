//! Whether one edit or command may begin.

use std::sync::LazyLock;

use serde::Deserialize;
use serde_json::{Value, json};

use super::{Task, refused};
use crate::{
    Args,
    facts::{FACTS, lists},
    path::Pure,
    shown,
};

/// The user's folder, as the engine names it.
const WORKSPACE: &str = "/workspace/";
/// The user's whole folder, as they may spell it.
pub(super) const WHOLE: [&str; 4] = [".", "./", "/workspace", "/workspace/"];
/// The folder of saved artifacts.
const ARTIFACTS: &str = "artifacts";

#[derive(Deserialize)]
struct Choices {
    /// The tools that write a file.
    web_writers: Vec<String>,
    /// The others that change nothing but the user's own workspace, their previews and their sites.
    web_contained: Vec<String>,
    kind_extension: std::collections::HashMap<String, Vec<String>>,
}

static CHOICES: LazyLock<Choices> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/choices.json"))
        .expect("contracts/choices.json holds the writers")
});

/// Whether all that a tool changes in Jarvis Web is the user's own. Nobody else has anything there, so it
/// does not matter whose words named a file.
pub fn is_contained(tool: &str) -> bool {
    lists(&CHOICES.web_writers, tool) || lists(&CHOICES.web_contained, tool)
}

/// No report or page is written as a file.
static PAGE: LazyLock<String> = LazyLock::new(|| {
    let texts: Value = serde_json::from_str(include_str!("../../../../contracts/texts.json"))
        .expect("contracts/texts.json is JSON");
    let text = texts.pointer("/artifacts/page").and_then(Value::as_str);
    text.expect("contracts/texts.json has the sentence").into()
});

/// What a request may change, and what its words ask of the user's sites.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Work {
    /// The user's folder on this PC, links followed.
    pub root: String,
    pub task: Task,
    /// Whether a replacement of a document still waits for an answer.
    pub reviews: bool,
}

/// Why something may not be done, and the kind of reason.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct No {
    pub text: String,
    pub reason: &'static str,
}

fn no(name: &str, reason: &'static str) -> No {
    let text = refused(name).into();
    No { text, reason }
}

impl Work {
    /// Whether a file is one of the user's folder, where all may change.
    pub fn is_inside(&self, value: &str) -> bool {
        let root = Pure::new(&self.root);
        root.join(value).is_inside(&root)
    }

    /// Whether an edit or a command may begin. The user's folder is theirs alone, so all in it may change
    /// without a question: what they do not want changed is for the model to keep to.
    pub fn allow(&self, name: &str, args: &Args) -> Result<(), No> {
        if name == "run_command" {
            return Ok(());
        }
        let is_document = lists(&FACTS.web.documents, name);
        let destination = if is_document { "output" } else { "path" };
        let given = args.get(destination).map(shown::text);
        let root = Pure::new(&self.root);
        let target = root.join(given.as_deref().unwrap_or_default());
        if name == "write_file" && is_page_of_artifacts(&root, &target) {
            return Err(No {
                text: PAGE.clone(),
                reason: "target",
            });
        }
        if !lists(&CHOICES.web_writers, name) || !target.is_inside(&root) {
            return Err(no("outside", "target"));
        }
        if is_document && self.reviews {
            return Err(no("review", "denied"));
        }
        Ok(())
    }

    /// The answer to the engine about an edit or a command.
    pub fn answer(&self, name: &str, args: &Args) -> Value {
        let mut args = args.clone();
        if let Some(Value::String(path)) = args.get_mut("path") {
            let short = path.trim_matches(super::check::is_space);
            *path = short.strip_prefix(WORKSPACE).unwrap_or(short).into();
        }
        match self.allow(name, &args) {
            Err(No { text, reason }) => json!({"ok": false, "text": text, "reason": reason}),
            Ok(()) => json!({"ok": true}),
        }
    }
}

/// Whether Python takes a value for yes.
pub fn is_something(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(yes) => *yes,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(words) => !words.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(items) => !items.is_empty(),
    }
}

/// Whether a file is a web page in the folder of artifacts, which only the artifact tools write.
fn is_page_of_artifacts(root: &Pure, target: &Pure) -> bool {
    target.below(&root.join(ARTIFACTS)).is_some() && is_page(target.name())
}

/// Whether the engine was refused a file only for its place, by the path it gave: the page belongs elsewhere,
/// and that it was tried there says nothing of the rest of the work.
pub fn is_misplaced(name: &str, path: &str) -> bool {
    let root = Pure::new(WORKSPACE);
    name == "write_file" && is_page_of_artifacts(&root, &root.join(path))
}

/// Whether a file is a web page by its name.
fn is_page(name: &str) -> bool {
    let name = name.to_lowercase();
    let extension = name.rsplit_once('.').map(|(_, extension)| extension);
    extension.is_some_and(|extension| lists(&CHOICES.kind_extension["html"], extension))
}
