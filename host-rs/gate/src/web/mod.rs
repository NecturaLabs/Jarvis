//! What the user's words allow in a web chat (ADR 0066, 0067).
//!
//! Edits and commands in the user's own folder need no question ([`allow`]). Before others see something of
//! the user's sites, the model is asked what a request wants ([`check`]), with the user's own words alone. A
//! standing instruction is kept in the user's words ([`instruction`]).

pub mod allow;
pub mod check;
pub mod instruction;
mod words;

pub use words::instruction_text;

use std::collections::BTreeMap;

use serde::Deserialize;

/// What the check read in the user's words, by name, as Python keeps it.
#[derive(Clone, Debug, Default, PartialEq, Eq, Deserialize)]
#[serde(transparent)]
pub struct Task(pub BTreeMap<String, String>);

impl Task {
    pub fn get(&self, key: &str) -> &str {
        self.0.get(key).map_or("", String::as_str)
    }

    pub fn is(&self, key: &str) -> bool {
        self.get(key) == "yes"
    }

    pub fn set(&mut self, key: &str, value: impl Into<String>) {
        self.0.insert(key.into(), value.into());
    }
}

/// The label of a check that could not finish. It holds nothing back that was not ruled out before, and
/// never stands for a wish to publish.
pub const UNFINISHED: &str = "UNFINISHED";
/// The label of words that ask for no change.
pub const READ: &str = "READ";
/// The label of a request that was stopped or is over: nothing may begin any more.
pub const STOPPED: &str = "STOPPED";

/// The words of a refusal.
fn refused(name: &str) -> &'static str {
    &crate::facts::FACTS.web.refused[name]
}
