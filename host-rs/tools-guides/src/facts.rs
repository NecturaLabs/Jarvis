//! What Python and Rust must agree on about guides, from `contracts/skills.json`.

use std::{collections::HashMap, path::PathBuf, sync::LazyLock};

use jarvis_tools_web::facts::fill;
use serde::Deserialize;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/skills.json"))
        .expect("contracts/skills.json holds every fact")
});

#[derive(Deserialize)]
pub struct Facts {
    pub limits: Limits,
    pub shipped: Shipped,
    pub omarchy: Omarchy,
    /// Jarvis's own words about a plugin's guide that is not meant for it as written, by its name.
    pub caveats: HashMap<String, String>,
    pub web: Web,
    said: HashMap<String, HashMap<String, String>>,
}

/// Those with `bytes` in their name are bytes of a file or a text, the rest characters or counts.
#[derive(Deserialize)]
pub struct Limits {
    pub own: Own,
    pub plugins: Plugins,
    pub omarchy: OmarchyLimits,
    pub part: Part,
}

#[derive(Deserialize)]
pub struct Own {
    pub count: usize,
    pub description: usize,
    /// All descriptions together, so that the prompt keeps its size.
    pub descriptions: usize,
    pub bytes: usize,
}

#[derive(Deserialize)]
pub struct Plugins {
    pub marketplace_bytes: usize,
    pub entries: usize,
    pub bytes: usize,
    /// Guides read from one plugin.
    pub of_one: usize,
    pub count: usize,
    pub description: usize,
    /// Of a description, before it is cut for the prompt.
    pub description_read: usize,
    pub descriptions: usize,
    pub always_on_bytes: usize,
    pub always_on_total_bytes: usize,
    pub folder_name: usize,
    /// Of the address's digest in a folder's name.
    pub digest: usize,
}

#[derive(Deserialize)]
pub struct OmarchyLimits {
    pub bytes: usize,
    pub description: usize,
    pub summary: usize,
    /// Names, summaries and file names together, in the prompt and the schema.
    pub catalog: usize,
    /// Of a file's digest, which names its version.
    pub version: usize,
    /// A part's title and continuation lines, and the marks the agent puts around it.
    pub headroom: usize,
    /// The most that the list of headings takes of part 1.
    pub index: usize,
    pub heading: usize,
    /// A result with less room than this gets the short note.
    pub short_below: usize,
}

#[derive(Deserialize)]
pub struct Part {
    /// The least a part holds, so that a tiny room never loops.
    pub least: usize,
    /// The line that says which part this is.
    pub note: usize,
    /// The marks the agent puts around outside text.
    pub wrapper: usize,
}

#[derive(Deserialize)]
pub struct Shipped {
    pub web_only: Vec<String>,
    /// The user's own guide may have one of these names.
    pub may_be_replaced: Vec<String>,
}

#[derive(Deserialize)]
pub struct Omarchy {
    pub root: PathBuf,
    pub file: String,
    pub not_by_voice: Vec<String>,
    pub coding_only: Vec<String>,
    pub summaries: HashMap<String, String>,
    pub notes: HashMap<String, String>,
    pub note: String,
    pub short_note: String,
}

#[derive(Deserialize)]
pub struct Web {
    pub purposes: HashMap<String, String>,
    /// The guide to research on the web, which is another one there.
    pub research: String,
}

/// One of the texts that Python says as well.
pub fn say(about: &str, what: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[about][what], with)
}
