//! The guides Jarvis shows the model: instructions for a kind of task, read when one needs them.
//!
//! There are four kinds and no other: Jarvis's own, the user's in Jarvis's settings folder, those of the
//! plugins the user enabled, and Omarchy's. Nothing of a coding agent's setup is ever looked at. Python
//! says where the folders are and keeps what was read when it started. So the list in the prompt and the
//! texts are of one time, and nothing of them stays here between two calls.

mod facts;
mod front;
mod json;
pub mod market;
mod omarchy;
pub mod opened;
mod own;
mod parts;
pub mod plugins;
mod prompt;
mod read;
pub mod shelf;
mod shipped;
pub mod text;

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

/// Whose words a guide holds.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Kind {
    Shipped,
    /// The user's own, trusted as their settings are.
    Own,
    /// Outside text.
    Plugin,
}

#[derive(Clone, Debug, Serialize)]
struct Guide {
    name: String,
    /// Its line in the prompt.
    description: String,
    body: String,
    kind: Kind,
    /// The tools it needs. A channel that lacks one does not list it.
    requires: Vec<String>,
}

/// Where the guides lie, besides those in this program.
#[derive(Deserialize)]
struct Places {
    /// The folder of the user's own guides.
    own: PathBuf,
    /// The folder that plugins are downloaded to, and which of them count.
    plugins: PathBuf,
    settings: plugins::Settings,
    omarchy: omarchy::Place,
}

pub fn knows(name: &str) -> bool {
    ["list_guides", "guides_prompt", "read_skill", "os_skill"].contains(&name)
}

/// Does one call, and nothing when Python must. It waits for the disk.
pub fn call(name: &str, args: Value, setting: Value) -> Option<Value> {
    match name {
        "list_guides" => Some(json!({"done": list(&from(setting)?)})),
        "guides_prompt" => Some(json!({"done": prompt::section(&from(args)?)})),
        "read_skill" => answer(read::read(&from(args)?, &from(setting)?)),
        "os_skill" => answer(omarchy::read(&from(args)?, &from(setting)?)),
        _ => None,
    }
}

/// Every guide there is, for a desktop and for the web, which has none but Jarvis's own.
fn list(places: &Places) -> Value {
    let (own, left_out) = own::read(&places.own);
    let plugins = plugins::load(&places.settings, &places.plugins);
    let desktop = desktop(own, &plugins.listed);
    json!({
        "desktop": desktop,
        "web": shipped::web(),
        "left_out": left_out,
        "plugins": plugins,
        "omarchy": omarchy::installed(&places.omarchy),
    })
}

/// Jarvis's guides, the user's and those of plugins, whose names never take the place of another.
fn desktop(own: Vec<Guide>, plugins: &[Guide]) -> Vec<Guide> {
    let mut guides = shipped::desktop();
    guides.extend(own);
    let first = guides.len();
    for guide in plugins {
        if guides[..first].iter().all(|taken| taken.name != guide.name) {
            guides.push(guide.clone());
        }
    }
    guides
}

/// The guides of one kind of Jarvis, for its system prompt.
pub struct Library {
    is_web: bool,
    guides: Vec<Guide>,
    plugins: plugins::Loaded,
    omarchy: Vec<omarchy::Guide>,
}

/// Which system prompt a list of guides is for.
pub struct Listed<'a> {
    /// `voice` or `chat`.
    pub channel: &'a str,
    pub coding: bool,
    /// The tools the model has.
    pub offered: Vec<String>,
}

impl Library {
    /// Reads the user's own guides in the folder `own`, those of the plugins that `settings`
    /// (`[plugins]`) enables below `plugins`, and Omarchy's. It waits for the disk.
    pub fn of_desktop(own: &Path, plugins: &Path, settings: Value) -> Option<Self> {
        let plugins = plugins::load(&from(settings)?, plugins);
        Some(Self {
            is_web: false,
            guides: desktop(own::read(own).0, &plugins.listed),
            plugins,
            omarchy: omarchy::installed(&omarchy::Place::of_system()).guides,
        })
    }

    /// Those of Jarvis Web, which has none but Jarvis's own.
    pub fn of_web() -> Self {
        Self {
            is_web: true,
            guides: shipped::web(),
            plugins: plugins::Loaded::default(),
            omarchy: Vec::new(),
        }
    }

    /// A guide as `read_skill` takes it, when the model `has` every tool that it needs.
    pub fn guide(&self, name: &str, has: impl Fn(&str) -> bool) -> Option<Value> {
        let guide = self.guides.iter().find(|guide| guide.name == name)?;
        let is_usable = guide.requires.iter().all(|tool| has(tool));
        is_usable.then(|| json!({"name": guide.name, "body": guide.body, "kind": guide.kind}))
    }

    /// The list in the prompt, and the whole text of the guides that are always on there.
    pub fn prompt(&self, of: Listed<'_>) -> (String, String) {
        let slot = if of.coding { "coding" } else { of.channel };
        let reads = of.offered.iter().any(|tool| tool == "read_skill");
        let listed = prompt::section(&prompt::Args {
            guides: self.guides.iter().map(prompt::Listed::of).collect(),
            omarchy: self.omarchy.clone(),
            web: self.is_web,
            channel: of.channel.to_owned(),
            coding: of.coding,
            offered: Some(of.offered),
            reads,
            always_on: self.plugins.always_on(slot).to_vec(),
        });
        (listed, self.plugins.text(slot))
    }
}

/// How many guides of their own the user has in `folder`, and why any file was left out.
pub fn own_guides(folder: &Path) -> (usize, Vec<String>) {
    let (guides, left_out) = own::read(folder);
    (guides.len(), left_out)
}

/// What was read, or why not in words for the model.
fn answer(read: Result<Value, String>) -> Option<Value> {
    Some(match read {
        Ok(read) => json!({"done": read}),
        Err(why) => json!({"failed": {"kind": "operation", "text": why}}),
    })
}

fn from<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}
