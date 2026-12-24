//! What `jarvisctl` takes on its command line, and how a line is read.

mod read;
mod values;

use std::{collections::HashMap, sync::LazyLock};

pub use jarvis_settings::words::filled;
pub use read::{Asked, Read, Wrong, is_agent, read};
use serde::Deserialize;
use serde_json::{Map, Value};
pub use values::seconds;

/// Commands that are refused in some case, and how.
#[derive(Deserialize)]
pub struct Refused {
    commands: Vec<String>,
    said: String,
}

impl Refused {
    pub fn has(&self, command: &str) -> bool {
        self.commands.iter().any(|one| one == command)
    }

    pub fn said(&self, command: &str) -> String {
        filled(&self.said, &[("command", command)])
    }
}

/// `contracts/jarvisctl.json`.
#[derive(Deserialize)]
pub struct Line {
    pub usage: String,
    pub description: String,
    pub arguments: Vec<Argument>,
    /// The option every command has, for an answer in JSON.
    pub agent: Argument,
    /// How `status` says why there is no state of the model.
    pub no_model: HashMap<String, String>,
    pub overview: Overview,
    pub shown: Shown,
    /// What it says of itself, when it cannot do what a line asks for.
    pub said: HashMap<String, String>,
    /// What `pause`, `resume` and `hush` say.
    pub control: HashMap<String, String>,
    pub archive: Archive,
    pub memory: Memory,
    pub unload: HashMap<String, String>,
    /// What a model server on another computer, or for others, is called and may lack.
    pub server: HashMap<String, String>,
    /// What `model` shows.
    pub model: HashMap<String, String>,
    /// What `webchat` says, but for `serve`.
    pub webchat: HashMap<String, String>,
    /// What sets up, starts or changes the model server, which the sandbox never does.
    pub live_only: Refused,
    /// What waits on a person or has no end, and so no answer for an agent.
    pub interactive: Refused,
    /// What `-p` says beside the reply.
    pub print: HashMap<String, String>,
    /// How it tells that a long answer goes on.
    pub progress: Progress,
    pub groups: Vec<Group>,
    /// The last lines of the list of commands.
    pub closing: Vec<String>,
}

/// What says that a long answer goes on.
#[derive(Deserialize)]
pub struct Progress {
    /// So often while the same work goes on.
    pub still_at_it_s: u64,
    /// So many letters of a tool's name.
    pub tool_characters: usize,
    pub said: HashMap<String, String>,
}

/// What it says without a command.
#[derive(Deserialize)]
pub struct Overview {
    /// How the states of a systemd unit are named.
    pub units: HashMap<String, String>,
    /// So many days before the login at Spotify ends, it is to be renewed.
    pub renew_days: i64,
    pub said: HashMap<String, String>,
}

/// What the settings commands say.
#[derive(Deserialize)]
pub struct Shown {
    /// Where the models of the wake words lie in the data folder, and how their files end.
    pub wake_folder: String,
    pub wake_suffix: String,
    pub said: HashMap<String, String>,
    /// So many letters of what a tool does fit beside its name.
    pub tool_characters: usize,
}

/// What `archive` writes and says.
#[derive(Deserialize)]
pub struct Archive {
    /// The events of the voice service that end a spoken conversation.
    pub voice_ends: Vec<String>,
    pub readme: Vec<String>,
    pub said: HashMap<String, String>,
}

/// What `memory` says.
#[derive(Deserialize)]
pub struct Memory {
    /// So many memories are shown of a longer list.
    pub newest: usize,
    /// What is typed to forget.
    pub yes: Vec<String>,
    pub said: HashMap<String, String>,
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
    /// Its value when it is not given.
    pub default: Option<Value>,
    /// What its value is, when that is not text.
    #[serde(default, rename = "type")]
    kind: String,
    #[serde(default)]
    pub choices: Vec<String>,
    /// What the help calls its value.
    pub shown: Option<String>,
    #[serde(default)]
    pub required: bool,
    /// Of those with the same number only one can be given.
    pub one_of: Option<u32>,
    /// Whether it asks for the version, and nothing else.
    #[serde(default)]
    pub version: bool,
    #[serde(default)]
    pub hidden: bool,
    #[serde(default)]
    pub help: String,
}

impl Argument {
    /// The name that what is given for it is kept by.
    fn key(&self) -> &str {
        self.options.first().unwrap_or(&self.name)
    }

    /// Its name as a program reads it.
    fn attribute(&self) -> String {
        self.key().trim_start_matches('-').replace('-', "_")
    }

    /// Its value, a number where it is one.
    fn typed(&self, value: &str) -> Value {
        let number = match &*self.kind {
            "int" | "count" => value.parse::<i64>().ok().map(Value::from),
            "speed" => value.parse::<f64>().ok().map(Value::from),
            _ => None,
        };
        number.unwrap_or_else(|| value.into())
    }

    /// What it is called when something is wrong with it.
    fn called(&self) -> String {
        match &self.options[..] {
            [] => self.shown.clone().unwrap_or_else(|| self.name.clone()),
            options => options.join("/"),
        }
    }

    fn is_needed(&self) -> bool {
        match self.options.is_empty() {
            true => self.takes == Some(Takes::One),
            false => self.required,
        }
    }

    /// Whether its value is a whole number.
    pub fn is_number(&self) -> bool {
        self.kind == "int"
    }

    fn allows(&self, value: &str) -> bool {
        self.choices.is_empty() || self.choices.iter().any(|choice| choice == value)
    }
}

impl Argument {
    /// What its value is called.
    pub fn metavar(&self) -> String {
        if let Some(shown) = &self.shown {
            return shown.clone();
        }
        if !self.choices.is_empty() {
            return format!("{{{}}}", self.choices.join(","));
        }
        match self.options.first() {
            None => self.name.clone(),
            Some(option) => {
                let name = self.to.as_deref().unwrap_or(option.trim_start_matches('-'));
                name.replace('-', "_").to_uppercase()
            }
        }
    }

    /// Its value as the usage shows it.
    pub fn value(&self) -> String {
        let name = self.metavar();
        match self.takes {
            Some(Takes::Optional) => format!("[{name}]"),
            Some(Takes::Any) => format!("[{name} ...]"),
            _ => name,
        }
    }

    /// The option with the value it takes.
    pub fn written(&self, option: &str) -> String {
        match self.takes {
            None => option.to_owned(),
            Some(_) => format!("{option} {}", self.value()),
        }
    }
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
    /// A command's name, as the file has it.
    pub fn command_name(&self, name: &str) -> Option<&str> {
        let mut names = self.groups.iter().flat_map(|group| &group.commands);
        names.find(|(one, _)| one == name).map(|(one, _)| &**one)
    }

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
