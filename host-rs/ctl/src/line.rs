//! What `jarvisctl` takes on its command line, from the file Python builds its parser from.

use std::sync::LazyLock;

use serde::Deserialize;
use serde_json::{Map, Value};

/// `contracts/jarvisctl.json`.
#[derive(Deserialize)]
pub struct Line {
    pub usage: String,
    pub description: String,
    pub arguments: Vec<Argument>,
    /// The option every command has, for an answer in JSON.
    pub agent: Argument,
    pub groups: Vec<Group>,
    /// The last lines of the list of commands.
    pub closing: Vec<String>,
}

#[derive(Deserialize)]
pub struct Group {
    pub title: String,
    #[serde(deserialize_with = "in_order")]
    pub commands: Vec<(String, Command)>,
}

#[derive(Deserialize)]
pub struct Command {
    pub summary: String,
    pub details: Option<String>,
    pub usage: Option<String>,
    #[serde(default)]
    pub arguments: Vec<Argument>,
    pub actions: Option<Actions>,
}

#[derive(Deserialize)]
pub struct Actions {
    pub shown: String,
    pub help: String,
    #[serde(deserialize_with = "in_order")]
    pub of: Vec<(String, Command)>,
}

#[derive(Default, Deserialize)]
pub struct Argument {
    /// How it is written; none when it is known by its place.
    #[serde(default)]
    pub options: Vec<String>,
    #[serde(default)]
    pub name: String,
    /// The name of its value, when that is not its first option.
    pub to: Option<String>,
    pub takes: Option<Takes>,
    #[serde(default)]
    pub choices: Vec<String>,
    /// What the help calls its value.
    pub shown: Option<String>,
    #[serde(default)]
    pub required: bool,
    /// Of those with the same number only one can be given.
    pub one_of: Option<u32>,
    #[serde(default)]
    pub hidden: bool,
    #[serde(default)]
    pub help: String,
}

#[derive(Clone, Copy, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum Takes {
    One,
    Optional,
    Any,
}

pub static LINE: LazyLock<Line> = LazyLock::new(|| {
    #[expect(
        clippy::expect_used,
        reason = "the file is part of the program, and tests read it"
    )]
    serde_json::from_str(include_str!("../../../contracts/jarvisctl.json"))
        .expect("the command line")
});

fn in_order<'de, D: serde::Deserializer<'de>>(from: D) -> Result<Vec<(String, Command)>, D::Error> {
    let named = Map::<String, Value>::deserialize(from)?;
    let each = named.into_iter().map(|(name, command)| {
        let command = serde_json::from_value(command).map_err(serde::de::Error::custom)?;
        Ok((name, command))
    });
    each.collect()
}

fn named<'a>(name: &str, among: &'a [(String, Command)]) -> Option<&'a Command> {
    among
        .iter()
        .find(|(one, _)| one == name)
        .map(|(_, command)| command)
}

impl Line {
    pub fn command(&self, name: &str) -> Option<&Command> {
        self.groups
            .iter()
            .find_map(|group| named(name, &group.commands))
    }
}

impl Command {
    pub fn action(&self, name: &str) -> Option<&Command> {
        named(name, &self.actions.as_ref()?.of)
    }
}
