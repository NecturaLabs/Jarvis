//! Every setting there is, from `contracts/settings.json`: its type, limits, default and rules.

use std::{collections::HashMap, fmt, sync::LazyLock};

use serde::{
    Deserialize, Deserializer,
    de::{MapAccess, Visitor},
};
use serde_json::Value;

pub static DEFINITION: LazyLock<Definition> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/settings.json"))
        .expect("contracts/settings.json is what this program was built with")
});

#[derive(Deserialize)]
pub struct Definition {
    /// Where more is told about each kind of problem.
    pub link: String,
    /// The kinds of problem that have no page there.
    pub unlinked: Vec<String>,
    /// Sections of the terminal client, which may be in an older file of the host.
    pub not_read: Vec<String>,
    /// Keys that are gone, by section.
    pub retired: Named<Vec<String>>,
    /// Keys of `[strata]` that its run config took the place of.
    pub replaced_by_run_config: Vec<String>,
    /// Voices a voice of the user's own may not be named after.
    pub bluetts_voices: Vec<String>,
    /// Ends of host names that are never on the internet.
    pub private_suffixes: Vec<String>,
    kinds: HashMap<String, String>,
    words: HashMap<String, String>,
    pub settings: Node,
}

impl Definition {
    /// The sentence for a kind of problem, or for a rule that was broken.
    pub fn say(&self, name: &str, filled: &[(&str, &str)]) -> String {
        let sentence = self.kinds.get(name).or_else(|| self.words.get(name));
        let mut said = sentence.expect("every sentence is in the contract").clone();
        for (field, value) in filled {
            said = said.replace(&format!("{{{field}}}"), value);
        }
        said
    }
}

/// One key, or what a list or a table is made of.
#[derive(Deserialize)]
pub struct Node {
    #[serde(flatten)]
    pub kind: Kind,
    #[serde(default)]
    pub rules: Vec<Rule>,
    #[serde(flatten)]
    pub limits: Limits,
    /// Whether it may be left unset.
    #[serde(default)]
    pub optional: bool,
    #[serde(default)]
    pub required: bool,
    /// What it is when the file does not name it. A section with one of its own has other
    /// values then than when the file names it without its keys.
    #[serde(default)]
    pub default: Option<Value>,
    /// What it does, in a sentence.
    #[serde(default)]
    pub about: String,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "lowercase")]
pub enum Kind {
    Section {
        called: String,
        #[serde(default)]
        strict: bool,
        keys: Named<Node>,
    },
    Bool,
    Int,
    Float,
    Text,
    Path,
    Choice {
        of: Vec<String>,
    },
    Either {
        of: Vec<Node>,
    },
    List {
        of: Box<Node>,
    },
    /// A table whose names are the user's own.
    Named {
        name: Option<Box<Node>>,
        of: Box<Node>,
    },
}

#[derive(Deserialize)]
pub struct Limits {
    #[serde(default)]
    pub strict: bool,
    pub min: Option<f64>,
    pub above: Option<f64>,
    pub max: Option<f64>,
    pub below: Option<f64>,
    pub min_length: Option<usize>,
    pub max_length: Option<usize>,
    pub pattern: Option<String>,
}

/// What is asked of a value beyond its type and limits.
#[derive(Deserialize)]
#[serde(untagged)]
pub enum Rule {
    Called(String),
    With(Numbered),
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Numbered {
    ZeroOrFrom(i64),
    OneLine(usize),
    EachOneLine(usize),
    AtMost(usize),
    MinLength(usize),
    MaxLength(usize),
}

/// A JSON object in the order it is written.
pub struct Named<T>(pub Vec<(String, T)>);

impl<T> Named<T> {
    pub fn get(&self, name: &str) -> Option<&T> {
        self.0
            .iter()
            .find(|(key, _)| key == name)
            .map(|(_, one)| one)
    }
}

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Named<T> {
    fn deserialize<D: Deserializer<'de>>(source: D) -> Result<Self, D::Error> {
        struct InOrder<T>(std::marker::PhantomData<T>);
        impl<'de, T: Deserialize<'de>> Visitor<'de> for InOrder<T> {
            type Value = Named<T>;
            fn expecting(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
                to.write_str("an object")
            }
            fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
                let mut found = Vec::new();
                while let Some(entry) = map.next_entry()? {
                    found.push(entry);
                }
                Ok(Named(found))
            }
        }
        source.deserialize_map(InOrder(std::marker::PhantomData))
    }
}

impl Node {
    /// The key at `path`, such as `audio.voice`.
    pub fn at(&self, path: &str) -> Option<&Node> {
        path.split('.')
            .try_fold(self, |node, name| match &node.kind {
                Kind::Section { keys, .. } => keys.get(name),
                _ => None,
            })
    }
}
