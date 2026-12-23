//! `contracts/services.json` and `contracts/updates.json`: the units, the numbers and the words
//! Python has too.

use std::{collections::HashMap, sync::LazyLock};

use serde::Deserialize;
use serde_json::{Map, Value};

use crate::{Refused, migrate::Moves};

pub static CONTRACT: LazyLock<Contract> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/services.json"))
        .expect("contracts/services.json is what this was built with")
});

/// Why a folder cannot be the workspace: from `contracts/files.json`, as the tools that write there
/// say it.
static OF_WORKSPACE: LazyLock<HashMap<String, String>> = LazyLock::new(|| {
    #[derive(Deserialize)]
    struct Files {
        workspace: HashMap<String, String>,
    }
    let files: Files = serde_json::from_str(include_str!("../../../contracts/files.json"))
        .expect("contracts/files.json is what this was built with");
    files.workspace
});

/// `contracts/updates.json`: what an update needs to know, and what it says.
pub static UPDATES: LazyLock<Updates> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/updates.json"))
        .expect("contracts/updates.json is what this was built with")
});

#[derive(Deserialize)]
pub struct Updates {
    pub programs: Programs,
    pub strata: StrataUpdates,
    pub own: Own,
    said: HashMap<String, String>,
}

/// Where the builds of the Rust programs are published and by which workflow, and their limits.
#[derive(Deserialize)]
pub struct Programs {
    pub repository: String,
    pub workflow: String,
    pub branch: String,
    /// The only kind of processor that builds are published for.
    pub machine: String,
    pub archive: String,
    /// The file beside the programs of a build with the SHA-256 of each.
    pub sums: String,
    /// Of the archive, and of each program in it.
    pub most_bytes: u64,
    /// Of the two files beside it.
    pub small_bytes: u64,
    pub export_s: u64,
    /// For the download of a published build and its checks.
    pub published_s: u64,
    pub build_s: u64,
    /// What Git writes out of a commit, to build from.
    pub folders: Vec<String>,
}

/// How Jarvis updates itself. The times are in seconds.
#[derive(Deserialize)]
pub struct Own {
    pub git_s: u64,
    pub sync_s: u64,
    pub systemctl_s: u64,
    /// For each check of the updated Jarvis.
    pub health_s: u64,
    /// To fetch the Rust programs, and to build them if that fails.
    pub programs_s: u64,
    /// The variables that lead Git to another checkout or change what it sees of one.
    pub git_context: Vec<String>,
    /// What every program of an update gets.
    pub environment: HashMap<String, String>,
    /// How the Jarvis that is in the checkout by then does its part of the update, for its Python.
    pub updated: String,
}

/// How Strata's own update commands are used.
#[derive(Deserialize)]
pub struct StrataUpdates {
    /// For its feed.
    pub check_s: u64,
    /// For the download and the test start of the model.
    pub update_s: u64,
    pub remove_s: u64,
    /// The endings of a model's file.
    pub models: Vec<String>,
}

#[derive(Deserialize)]
pub struct Contract {
    /// Lines that more than one unit has, or that a unit has only sometimes.
    pub blocks: HashMap<String, Vec<String>>,
    pub units: HashMap<String, Vec<String>>,
    pub memory_check: MemoryCheck,
    /// How long a command waits for the lock that a switch of modes holds.
    pub mode_lock_s: u64,
    /// How long a restarted model server may take to answer.
    pub server_ready_s: u64,
    /// What each mode is for, as a list of models shows it.
    pub modes: HashMap<String, String>,
    pub sandbox: Machine,
    /// The voice service's memory, without a speech model held in it.
    pub voice_memory_gib: u64,
    /// How much of `MemoryHigh` `MemoryMax` is.
    pub memory_max_percent: u128,
    pub moves: Moves,
    pub profile: Profile,
    pub loading: Loading,
    /// The files `uv` makes in an environment beside those of the packages, as a regular
    /// expression for the whole of a name in there.
    pub uv_files: String,
    said: HashMap<String, String>,
}

/// The settings that are the computer's and not the user's, which a new sandbox takes over. None of
/// the user's own: persona, places, accounts, folders, plugins, PC audio and recordings stay out.
#[derive(Deserialize)]
pub struct Machine {
    pub keys: Vec<String>,
    pub tables: Vec<String>,
    /// Of `[audio]`.
    pub audio: Vec<String>,
}

/// How the lines Strata writes while it loads a model are read, and what is shown for them.
#[derive(Deserialize)]
pub struct Loading {
    /// The one step that counts, as a regular expression.
    pub counted: String,
    pub counted_step: String,
    /// What a line has in it, in small letters, and what is shown then.
    pub steps: Vec<(String, String)>,
    pub unnamed_step: String,
}

#[derive(Deserialize)]
pub struct MemoryCheck {
    /// The shell's part of the check: only this exit of the check itself keeps the server from
    /// starting. One that is missing, will not run or crashes must not: systemd takes any exit
    /// from 1 to 254 as a reason to skip the start.
    pub only_if_short: String,
}

#[derive(Deserialize)]
pub struct Profile {
    /// Strata's picture reader on the processor, in the folder of each engine.
    pub reader: String,
    /// The same on an AMD card, beside it.
    pub gpu_reader: String,
    pub most_reader_threads: usize,
    /// What the reader makes of one picture at most, which Jarvis counts each one as.
    pub picture_tokens: u64,
    /// Longer, and a list of models cuts the name or what follows it.
    pub title_characters: usize,
    /// Keys of a run config that are about one launch, not about the model.
    pub launch_keys: Vec<String>,
    /// The options Strata keeps together, which load a speed projection.
    pub projection_flags: Vec<String>,
    /// The engine's options with a size, each with its setting in `[strata]`. A size of 0 is not
    /// passed on.
    pub sizes: Map<String, Value>,
}

/// Why something is refused: the contract's sentence `name` about these things.
pub fn refused(name: &str, about: &[(&str, &str)]) -> Refused {
    Refused(filled(&CONTRACT.said[name], about))
}

/// Why a folder cannot be the workspace.
pub fn of_workspace(name: &str, about: &[(&str, &str)]) -> String {
    filled(&OF_WORKSPACE[name], about)
}

/// A sentence of an update about these things.
pub fn of_updates(name: &str, about: &[(&str, &str)]) -> String {
    filled(&UPDATES.said[name], about)
}

/// The contract's sentence `name` about these things.
pub fn said(name: &str, about: &[(&str, String)]) -> String {
    let about: Vec<_> = about
        .iter()
        .map(|(name, what)| (*name, what.as_str()))
        .collect();
    filled(&CONTRACT.said[name], &about)
}

/// Puts each value in place of its `{name}`. What a value holds is not looked at again.
pub fn filled(text: &str, values: &[(&str, &str)]) -> String {
    let mut whole = String::new();
    let mut rest = text;
    while let Some((before, name, after)) = next_name(rest) {
        let value = values.iter().find(|(known, _)| *known == name);
        whole.push_str(before);
        whole.push_str(value.expect("every name of the contract is given").1);
        rest = after;
    }
    whole + rest
}

fn next_name(text: &str) -> Option<(&str, &str, &str)> {
    let (before, rest) = text.split_once('{')?;
    let (name, after) = rest.split_once('}')?;
    Some((before, name, after))
}
