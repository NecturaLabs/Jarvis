//! What `jarvisctl` takes on its command line, from the file Python builds its parser from.

use std::{collections::HashMap, sync::LazyLock};

pub use jarvis_settings::words::filled;
use serde::Deserialize;
use serde_json::{Map, Value};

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
    /// What `pause`, `resume` and `hush` say.
    pub control: HashMap<String, String>,
    pub archive: Archive,
    pub memory: Memory,
    pub unload: HashMap<String, String>,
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
    #[serde(default)]
    pub hidden: bool,
    #[serde(default)]
    pub help: String,
}

impl Argument {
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

    /// The argument that a word belongs to by its place, after what was given before it.
    ///
    /// Words for places that need not be filled stand together, before any option: which place one
    /// gets elsewhere is for Python to say.
    fn placed<'a>(
        &self,
        word: &'a str,
        given: &[(&str, Option<&str>)],
    ) -> Option<(&Argument, &'a str)> {
        let filled = |one: &Argument| given.iter().any(|(name, _)| *name == one.name);
        let mut places = self.arguments.iter().filter(|one| one.options.is_empty());
        let next = places.find(|one| one.takes == Some(Takes::Any) || !filled(one))?;
        let needed = next.takes == Some(Takes::One);
        let is_option = |(name, _): &(&str, _)| name.starts_with('-');
        // Those after an option are fine, too, when they are the first.
        let is_first = given.iter().all(is_option);
        let stands_together = is_first || !given.iter().any(is_option);
        ((needed || stands_together) && next.allows(word)).then_some((next, word))
    }
}

/// A line that is written out in full: its command, and the options with their values.
pub struct Asked<'a> {
    pub command: &'a str,
    /// For a command that has some.
    pub action: Option<&'a str>,
    of: &'static Command,
    given: Vec<(&'a str, Option<&'a str>)>,
}

fn was(option: &str, given: &[(&str, Option<&str>)]) -> bool {
    given.iter().any(|(name, _)| *name == option)
}

/// Whether a word asks for the answer for an agent.
pub fn is_agent(word: &str) -> bool {
    LINE.agent.options.iter().any(|option| option == word)
}

impl<'a> Asked<'a> {
    /// `None` for a line that needs more than this: short or wrong options, more words than it
    /// takes, values that look like options. Python reads those, and says what is wrong.
    pub fn read(words: &[&'a str]) -> Option<Self> {
        let mut words = words.iter().copied().peekable();
        while words.next_if(|word| is_agent(word)).is_some() {}
        let name = words.next()?;
        let mut command = LINE.command(name)?;
        let mut action = None;
        if command.actions.is_some() {
            while words.next_if(|word| is_agent(word)).is_some() {}
            let named = words.next()?;
            command = command.action(named)?;
            action = Some(named);
        }
        let mut given = Vec::new();
        while let Some(word) = words.next() {
            if is_agent(word) {
                // An action has no option for an agent.
                if action.is_some() {
                    return None;
                }
                continue;
            }
            if !word.starts_with('-') {
                let (next, value) = command.placed(word, &given)?;
                given.push((&*next.name, Some(value)));
                continue;
            }
            let (option, value) = match word.split_once('=') {
                Some((option, value)) => (option, Some(value)),
                None => (word, None),
            };
            let mut known = command.arguments.iter();
            let known = known.find(|one| one.options.iter().any(|name| name == option))?;
            let value = match (known.takes, value) {
                (None, None) => None,
                (Some(Takes::One), Some(value)) => Some(value),
                (Some(Takes::One), None) => Some(words.next_if(|word| !word.starts_with('-'))?),
                _ => return None,
            };
            if !value.is_none_or(|value| known.allows(value)) {
                return None;
            }
            let excludes = |one: &&Argument| {
                known.one_of.is_some() && one.one_of == known.one_of && !std::ptr::eq(*one, known)
            };
            let mut others = command.arguments.iter().filter(excludes);
            if others.any(|one| one.options.iter().any(|name| was(name, &given))) {
                return None;
            }
            given.push((option, value));
        }
        Some(Self {
            command: name,
            action,
            of: command,
            given,
        })
    }

    pub fn has(&self, option: &str) -> bool {
        was(option, &self.given)
    }

    /// The value of an option: the last one, as Python takes it.
    pub fn value(&self, option: &str) -> Option<&'a str> {
        let mut given = self.given.iter().rev();
        given.find(|(name, _)| *name == option)?.1
    }

    /// The whole number an option has, given or not. `None` when it is no number.
    pub fn number(&self, option: &str) -> Option<i64> {
        if let Some(given) = self.value(option) {
            return given.parse().ok();
        }
        let mut arguments = self.of.arguments.iter();
        let known = arguments.find(|one| one.options.iter().any(|name| name == option))?;
        known.default.as_ref()?.as_i64()
    }

    /// Whether all it needs is given.
    pub fn is_whole(&self) -> bool {
        let mut arguments = self.of.arguments.iter();
        arguments.all(|one| match one.options.is_empty() {
            true => one.takes != Some(Takes::One) || self.has(&one.name),
            false => !one.required || one.options.iter().any(|option| self.has(option)),
        })
    }

    /// Whether all it needs is given, and nothing with a value that could be wrong.
    pub fn is_plain(&self) -> bool {
        self.is_whole() && self.given.iter().all(|(_, value)| value.is_none())
    }

    /// All the values of an option, or the words in a place that takes several.
    pub fn values(&self, option: &str) -> Vec<&'a str> {
        let given = self.given.iter().filter(|(name, _)| *name == option);
        given.filter_map(|(_, value)| *value).collect()
    }

    /// Whether any option but the one for an agent is given.
    pub fn is_bare(&self) -> bool {
        self.given.is_empty()
    }
}
