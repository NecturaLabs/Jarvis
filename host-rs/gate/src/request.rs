//! What a request read, whose words it holds and what already ran in it.

use std::collections::{BTreeSet, HashMap, HashSet};

use jarvis_grounding::{Side, is_space};
use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Map, Value};

use crate::{
    facts::{FACTS, lists},
    path::Pure,
};

/// Reads what may be nothing, and must be said to be nothing: what is left out is an error.
pub fn told<'de, D, T>(from: D) -> Result<Option<T>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    Option::deserialize(from)
}

/// The arguments of a call, by name.
pub type Args = Map<String, Value>;

/// The user's own request, or one heard in what the PC plays, and all that came into it so far.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    /// Heard in what the PC plays, and not from the user.
    pub foreign: bool,
    /// The user lets those they hear act for them.
    pub delegated: bool,
    /// It runs because a job fell due.
    pub scheduled: bool,
    /// The PC played something that may have been taken for the user's words.
    pub overlap: bool,
    /// Which note began it, when no words of the user's did.
    pub noted: String,
    /// It read private text of this PC.
    pub private: bool,
    /// What the user typed or said, in order.
    pub words: Vec<String>,
    /// Where the outside text came from that is in it or that it remembers.
    pub outside: BTreeSet<String>,
    /// Where the first outside text came from that the request itself read.
    #[serde(deserialize_with = "told")]
    pub first_outside: Option<String>,
    /// That text, as far as it is kept.
    pub heard: Vec<Heard>,
    /// Where the text came from that is no longer kept.
    pub lost: BTreeSet<String>,
    /// How many characters of it are kept, the newest.
    pub keeps: usize,
    /// The paths that a listing printed, in plain form.
    pub printed: HashSet<String>,
    /// The calls that ran before any outside text came in, by tool.
    pub before: HashMap<String, Vec<Args>>,
    /// The files whose names and text it looked at, by their whole path.
    pub inspected: HashSet<String>,
}

/// A text from outside, as the model read it.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Heard {
    pub origin: String,
    pub text: String,
    /// Jarvis printed paths in it.
    pub listing: bool,
    pub entries: Vec<Reference>,
    /// What others wrote of it.
    pub prose: String,
}

/// A path that Jarvis printed.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Reference {
    pub path: String,
    /// The tool that printed it.
    pub source: String,
    /// Jarvis's own folder, when the path is in it.
    pub namespace: String,
    /// The path as it was printed, or as the file was asked for.
    pub spelling: String,
}

fn strip(path: &str) -> &str {
    path.trim_matches(|c| is_space(Side::Host, c))
}

/// The first characters of a text.
fn start(text: &str, characters: usize) -> &str {
    let end = text.char_indices().nth(characters);
    end.map_or(text, |(end, _)| &text[..end])
}

impl Request {
    /// The user's own words, with those they added while it ran.
    pub fn owner(&self) -> String {
        let words: Vec<_> = self.words.iter().map(String::as_str).collect();
        let words: Vec<_> = words
            .into_iter()
            .filter(|words| !words.is_empty())
            .collect();
        words.join("\n")
    }

    /// Notes that a text came into the request. `printed` are the paths Jarvis printed in it; a text
    /// without any gives none.
    pub fn saw(&mut self, heard: Heard, printed: HashSet<String>) {
        self.outside.insert(heard.origin.clone());
        if lists(&FACTS.origins.remembered, &heard.origin) {
            return;
        }
        if self.first_outside.is_none() {
            self.first_outside = Some(heard.origin.clone());
        }
        self.printed.extend(printed);
        if heard.text.is_empty() {
            return;
        }
        let text = start(&heard.text, self.keeps);
        if text.len() < heard.text.len() {
            self.lost.insert(heard.origin.clone());
        }
        let heard = Heard {
            text: text.to_owned(),
            prose: start(&heard.prose, self.keeps).to_owned(),
            ..heard
        };
        self.heard.push(heard);
        let size = |heard: &Heard| heard.text.chars().count();
        let mut kept: usize = self.heard.iter().map(size).sum();
        while kept > self.keeps && self.heard.len() > 1 {
            let removed = self.heard.remove(0);
            kept -= size(&removed);
            self.lost.insert(removed.origin);
        }
    }

    /// Notes that a call was let through. Before any outside text the user's request asked for it.
    pub fn ran(&mut self, tool: &str, args: Args) {
        if self.first_outside.is_none() {
            self.before.entry(tool.into()).or_default().push(args);
        }
    }

    /// Notes words that the user typed into it while it ran.
    pub fn added(&mut self, words: String) {
        self.words.push(words);
    }

    /// Makes a request that PC audio began the user's, as they spoke over it. What PC audio said stays
    /// outside text.
    pub fn take_over(&mut self, heard: String, overlap: bool) {
        if !self.foreign {
            return;
        }
        (self.foreign, self.delegated, self.overlap) = (false, false, overlap);
        let heard = Heard {
            origin: "pc_audio".into(),
            text: heard,
            listing: false,
            entries: vec![],
            prose: String::new(),
        };
        self.saw(heard, HashSet::new());
    }
}

/// Where the path of a call leads, links followed, and Jarvis's own folder. A path that no place can be
/// told of has none.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Place {
    pub root: String,
    pub at: String,
}

/// The project in Jarvis's own folder that a file is in: the folder just inside, or none for a file
/// directly in it.
fn project<'a>(path: &'a str, root: &Pure) -> Option<Option<&'a str>> {
    let path = Pure::new(path);
    if !path.is_inside(root) {
        return None;
    }
    let below = &path.parts[root.parts.len()..];
    Some(
        below
            .split_last()
            .and_then(|(_, folders)| folders.first().copied()),
    )
}

impl Heard {
    /// The text a path that Jarvis printed is compared with: never the names in a listing, nothing of a
    /// file about itself, and nothing of the files of a project in Jarvis's own folder about another of
    /// it, as a command may change those too.
    pub fn besides(&self, path: &str, place: Option<&Place>) -> &str {
        if !self.listing {
            return &self.text;
        }
        let place = place.filter(|place| self.knows(path, place));
        if self.is_of(path, place) || self.shares_project(place) {
            return "";
        }
        &self.prose
    }

    /// Whether a place is where this text would have the path lead. A path without a folder is in the one
    /// that the text's own files are of, which may be none.
    fn knows(&self, path: &str, place: &Place) -> bool {
        let own = self.entries.first().map(|entry| &entry.namespace);
        own == Some(&place.root) || strip(path).starts_with(['/', '~'])
    }

    /// Whether all of it is of the file at this path.
    fn is_of(&self, path: &str, place: Option<&Place>) -> bool {
        let known = |entry: &Reference| {
            !entry.path.is_empty() && place.is_some_and(|place| place.at == entry.path)
        };
        let read = |entry: &Reference| entry.source == "read_file" && entry.spelling == path;
        let mut entries = self.entries.iter();
        !self.entries.is_empty() && entries.all(|entry| known(entry) || read(entry))
    }

    fn shares_project(&self, place: Option<&Place>) -> bool {
        let Some(place) = place.filter(|place| !place.root.is_empty()) else {
            return false;
        };
        let root = Pure::new(&place.root);
        let Some(target) = project(&place.at, &root) else {
            return false;
        };
        let same = |entry: &Reference| {
            entry.namespace == place.root && project(&entry.path, &root) == Some(target)
        };
        !self.entries.is_empty() && self.entries.iter().all(same)
    }
}
