//! What the Jarvis host runs under: its systemd user units and the profile of its model server.
//!
//! Python's `jarvis_host/services.py` writes the same files for as long as `jarvisctl` is Python.
//! The lines of each unit and the words of each refusal are in `contracts/services.json`, for both.
//! The cases in `contracts/cases/services.json` hold both to the same bytes.

mod apply;
pub mod builds;
mod checkout;
mod contract;
pub mod efforts;
mod engine;
mod environment;
pub mod files;
pub mod keys;
pub mod lifecycle;
pub mod loading;
pub mod memory;
pub mod migrate;
pub mod mode;
mod newer;
mod place;
pub mod plugins;
mod profile;
pub mod profiles;
pub mod programs;
mod python;
mod ran;
pub mod record;
pub mod renew;
mod runconfig;
pub mod runner;
pub mod saving;
pub mod server;
pub mod setup;
pub mod signals;
mod statefile;
pub mod steps;
mod strata;
pub mod strataupdate;
pub mod switching;
pub mod systemd;
pub mod terminal;
mod timer;
pub mod unfinished;
pub mod uninstall;
pub mod units;
pub mod update;
pub mod ways;
pub mod workspace;

use std::fmt;

pub use contract::{of_updates, said as sentence};
pub use engine::{control_in_use, stranded_files, version_key};
pub use place::Place;
pub use profile::{due_expert_seed, picture_tokens, strata_profile, write_strata_profile};
pub use python::{general, holds, reason, text_of, trouble};
pub use runconfig::{RunConfig, model_name, model_title, read_run_config, reads_pictures};
pub use strata::{Mode, Role, Strata};

/// The sentence `name` of `contracts/services.json`, which is about nothing else.
pub fn said(name: &str) -> String {
    contract::said(name, &[])
}

/// The same about something, each value in place of its `{name}`.
pub fn said_of(name: &str, about: &[(&str, String)]) -> String {
    contract::said(name, about)
}

/// Why something cannot be served or written, in the words people see.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Refused(pub String);

impl fmt::Display for Refused {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str(&self.0)
    }
}

impl std::error::Error for Refused {}

/// Why a unit or the profile was not written.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum NotWritten {
    /// It would not be right.
    Refused(Refused),
    /// The file cannot be written.
    File(Refused),
}

impl From<Refused> for NotWritten {
    fn from(why: Refused) -> Self {
        Self::Refused(why)
    }
}

impl From<NotWritten> for Refused {
    fn from(why: NotWritten) -> Self {
        match why {
            NotWritten::Refused(why) | NotWritten::File(why) => why,
        }
    }
}
