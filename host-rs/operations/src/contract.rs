//! The files of `contracts/operations/`, and the other contracts that they take values from.

use std::{
    collections::{BTreeMap, HashMap},
    sync::LazyLock,
};

use serde::Deserialize;
use serde_json::{Map, Value};

use crate::offer::{Channel, Front};

macro_rules! files {
    ($folder:literal: $($name:literal)*) => {
        [$(($name, include_str!(concat!("../../../contracts/", $folder, $name, ".json")))),*]
    };
}

const GROUPS: [(&str, &str); 15] = files!(
    "operations/": "core" "music" "sound" "screen" "apps" "system" "files" "artifacts" "everyday" "web" "browser"
    "schedule" "guides" "jarvis" "documents"
);
const OTHERS: [(&str, &str); 15] = files!(
    "": "calculator" "choices" "desktop" "doctor" "document" "files" "languages" "limits" "media" "memory"
    "memory_tools" "processes" "schedule" "skills" "texts"
);

/// What a file of `contracts/operations/` holds.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct File {
    /// What its tools are for. Without it they are in no group.
    pub summary: Option<String>,
    /// Phrases that go behind the summary, each with the tools of which one must be there.
    #[serde(default)]
    pub parts: Map<String, Value>,
    /// Who has those that say nothing of it themselves.
    #[serde(default)]
    offered: Rule,
    pub operations: Map<String, Value>,
}

/// Who is offered a tool: everyone, unless it says otherwise.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(deny_unknown_fields, default)]
pub struct Rule {
    channel: Option<Channel>,
    only_to: Vec<Front>,
    not_to: Vec<Front>,
    /// Flags that must all hold.
    pub when: Vec<String>,
    /// It is how Jarvis answers, so nobody can switch it off.
    pub always: bool,
}

impl Rule {
    pub fn holds(
        &self,
        front: Option<Front>,
        channel: Channel,
        flag: &impl Fn(&str) -> bool,
    ) -> bool {
        let is_front = |one: &Front| Some(*one) == front;
        self.channel.is_none_or(|only| only == channel)
            && (self.only_to.is_empty() || self.only_to.iter().any(is_front))
            && !self.not_to.iter().any(is_front)
            && self.when.iter().all(|name| flag(name))
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Index {
    groups: Vec<String>,
    pub fronts: HashMap<Front, Channel>,
    pub flags: Map<String, Value>,
    pub classes: Classes,
    pub answer: Answer,
    /// What the agent itself asks of a look-up, beside the tool's own arguments.
    pub agent_arguments: Map<String, Value>,
    pub web: Engine,
    order: Vec<String>,
}

/// What `[boundaries.classes]` may name although no channel here has it.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Classes {
    /// Every tool that needs one of these.
    flags: Vec<String>,
    names: Vec<String>,
    /// Names of earlier versions, each with the tools that do its work now.
    pub former: HashMap<String, Vec<String>>,
}

/// How much the model can write at once.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Answer {
    /// About how many letters a token has.
    pub token_characters: usize,
    /// More than any has, for a limit that never cuts a reply.
    pub token_characters_most: usize,
    pub write_file_characters: usize,
}

/// What the engine of Jarvis Web does itself, and how it calls what it does not.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Engine {
    pub engine_has: Vec<String>,
    /// Its own tools by the one whose setting holds for them too.
    pub engine_calls: Map<String, Value>,
    pub takes_words_of: Vec<String>,
    /// What the model has to load first, by the name of a tool or by what comes before its first `_`.
    pub groups: HashMap<String, String>,
    /// Tools that the model calls by one name, by that.
    pub merged: BTreeMap<String, Merged>,
    /// Where results come from, by the name of a tool or by what comes before its first `_`.
    pub origins: HashMap<String, String>,
}

/// Several tools under one name.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Merged {
    pub of: Vec<String>,
    pub description: String,
    pub parameters: Value,
    /// The arguments that say what a call acts on.
    pub targets: Vec<String>,
}

/// One definition: a tool, or with an `@` in its name another one of the same tool.
pub struct Defined {
    pub name: &'static str,
    pub raw: &'static Map<String, Value>,
    pub rule: Rule,
}

impl Defined {
    /// The name the model knows it by.
    pub fn tool(&self) -> &'static str {
        self.name.split('@').next().unwrap_or(self.name)
    }
}

/// Every group's file, in the order the groups are declared.
pub static FILES: LazyLock<Vec<(&str, File)>> = LazyLock::new(|| {
    let read = |(name, text)| (name, serde_json::from_str(text).expect("a file of tools"));
    let files: Vec<(&str, File)> = GROUPS.into_iter().map(read).collect();
    assert!(
        files.iter().map(|(name, _)| name).eq(&INDEX.groups),
        "the groups of index.json"
    );
    files
});
pub static INDEX: LazyLock<Index> = LazyLock::new(|| {
    let text = include_str!("../../../contracts/operations/index.json");
    serde_json::from_str(text).expect("the index of the tools")
});
/// Every definition, in the order in which the model gets the tools.
pub static DEFINED: LazyLock<Vec<Defined>> = LazyLock::new(|| {
    let all = FILES.iter().flat_map(|(_, file)| {
        file.operations.iter().map(|(name, raw)| {
            let raw = raw.as_object().expect("a tool is an object");
            let rule = raw
                .get("offered")
                .map(|rule| Rule::deserialize(rule).expect("a rule"));
            let rule = rule.unwrap_or_else(|| file.offered.clone());
            let is_known = |flag: &String| INDEX.flags.contains_key(flag);
            assert!(rule.when.iter().all(is_known), "the flags of {name}");
            (name.as_str(), Defined { name, raw, rule })
        })
    });
    let mut all: HashMap<&str, Defined> = all.collect();
    let ordered = INDEX
        .order
        .iter()
        .map(|name| all.remove(name.as_str()).expect("a tool"));
    let ordered = ordered.collect();
    assert!(all.is_empty(), "each tool has its place in the order");
    ordered
});
static CONTRACTS: LazyLock<HashMap<&str, Value>> = LazyLock::new(|| {
    let read = |(name, text)| (name, serde_json::from_str(text).expect("a contract"));
    OTHERS.into_iter().map(read).collect()
});

/// A value of another contract by its path, such as `schedule.repeats`.
pub fn elsewhere(path: &str) -> Option<&'static Value> {
    let (file, rest) = path.split_once('.')?;
    rest.split('.')
        .try_fold(CONTRACTS.get(file)?, |value, step| value.get(step))
}

/// A number of another contract that is there.
pub fn number(path: &str) -> usize {
    let number = elsewhere(path).and_then(Value::as_u64);
    usize::try_from(number.expect("a number of the contracts")).unwrap_or(usize::MAX)
}

/// The tools by the names the model knows them by, in its order. One with two definitions is there
/// twice.
pub fn names() -> impl Iterator<Item = &'static str> {
    DEFINED.iter().map(Defined::tool)
}

/// Whether a tool is how Jarvis answers, so that nobody can switch it off.
pub fn always_offered(tool: &str) -> bool {
    DEFINED
        .iter()
        .any(|one| one.tool() == tool && one.rule.always)
}

/// Whether `[boundaries.classes]` may name `tool`: one that a channel of this computer has under some
/// settings, or one of those that `index.json` adds.
pub(crate) fn may_be_named(tool: &str) -> bool {
    let Classes {
        flags,
        names,
        former,
    } = &INDEX.classes;
    let is_added = |one: &Defined| one.rule.when.iter().any(|flag| flags.contains(flag));
    let is_had = |one: &Defined| {
        [Channel::Voice, Channel::Chat]
            .into_iter()
            .any(|channel| one.rule.holds(None, channel, &|_| true))
    };
    names.iter().any(|name| name == tool)
        || former.contains_key(tool)
        || DEFINED
            .iter()
            .any(|one| one.tool() == tool && (is_added(one) || is_had(one)))
}
