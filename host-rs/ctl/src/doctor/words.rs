//! What `jarvisctl doctor` looks for and says. `doctorfacts.py` reads it, too.

use std::{collections::HashMap, sync::LazyLock};

use jarvis_settings::words::filled;
use serde::Deserialize;

use crate::forget::marked;

/// `contracts/doctor.json`.
#[derive(Deserialize)]
pub struct Knows {
    pub tools: Vec<String>,
    /// Lists what plays and records.
    pub graph_tool: String,
    pub optional_tools: Vec<Optional>,
    pub browser: Browser,
    /// Asks the shell whether the screen is locked.
    pub lock_query: Vec<String>,
    /// The engines that are given the file of their speech model.
    pub file_engines: Vec<String>,
    /// The voice that sings when the one that speaks is not Kokoro's.
    pub singing_voice: String,
    pub azure_python: String,
    /// So many files that were left out are named.
    pub most_skipped: usize,
    /// The first Control that samples as the model's card says while its engine drafts.
    pub samples_with_mtp: String,
    /// The protocol of each program.
    pub programs: HashMap<String, u32>,
    pub speech: Speech,
    /// What each setting of `[tools]` is about.
    pub tools_of: Vec<(String, String)>,
    /// What is named when it takes too long.
    pub parts: HashMap<String, String>,
    said: HashMap<String, String>,
}

#[derive(Deserialize)]
pub struct Optional {
    pub tool: String,
    pub package: String,
    pub without: String,
}

#[derive(Deserialize)]
pub struct Browser {
    pub program: String,
    pub on_path: Vec<String>,
    /// Where one lies in the user's folder; `*` is any part of a name.
    pub in_home: Vec<String>,
}

#[derive(Deserialize)]
pub struct Speech {
    pub name: String,
    pub version: u32,
}

pub static KNOWS: LazyLock<Knows> = LazyLock::new(|| {
    #[expect(
        clippy::expect_used,
        reason = "the file is part of the program, and tests read it"
    )]
    serde_json::from_str(include_str!("../../../../contracts/doctor.json"))
        .expect("what the doctor knows")
});

/// The sentence `name` about these things.
pub fn say(name: &str, about: &[(&str, &str)]) -> String {
    filled(&KNOWS.said[name], about)
}

/// Something that was looked at: whether it is right, what it is, and how to mend it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Check {
    pub ok: bool,
    pub what: String,
    pub fix: String,
}

impl Check {
    pub fn new(ok: bool, what: String, fix: String) -> Self {
        Self { ok, what, fix }
    }

    /// The sentences `what` and `fix` about these things.
    pub fn of(ok: bool, what: &str, fix: &str, about: &[(&str, &str)]) -> Self {
        Self::new(ok, say(what, about), say(fix, about))
    }

    /// The line for people.
    pub fn line(&self, coloured: bool) -> String {
        let Self { ok, what, fix } = self;
        match ok {
            true => format!("{} {what}", marked("ok", "32", coloured)),
            false if fix.is_empty() => format!("{} {what}", marked("FAIL", "1;31", coloured)),
            false => format!("{} {what}  -> {fix}", marked("FAIL", "1;31", coloured)),
        }
    }
}

/// What one part of the doctor found.
#[derive(Debug, Default)]
pub struct Part {
    pub checks: Vec<Check>,
    pub notes: Vec<String>,
}

impl Part {
    pub fn check(&mut self, check: Check) {
        self.checks.push(check);
    }

    pub fn note(&mut self, name: &str, about: &[(&str, &str)]) {
        self.notes.push(say(name, about));
    }

    pub fn add(&mut self, other: Self) {
        self.checks.extend(other.checks);
        self.notes.extend(other.notes);
    }
}

impl From<Check> for Part {
    fn from(check: Check) -> Self {
        Self {
            checks: vec![check],
            notes: Vec::new(),
        }
    }
}
