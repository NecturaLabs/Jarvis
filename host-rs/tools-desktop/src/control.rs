//! `wpctl` and `playerctl`: a short command to a server that runs already, and its answer.

use std::io;

use crate::{
    facts::{FACTS, say},
    failed::Failed,
    run::{Environment, Limits, said},
};

/// What `playerctl` says when nothing that plays is open.
const NO_PLAYERS: &str = "No players found";
/// More than any of them answers.
const ANSWER: u64 = 1 << 20;

/// Why there is no answer.
#[derive(Debug, PartialEq, Eq)]
pub enum Trouble {
    /// It is not there, or could not be started.
    Missing,
    /// It was told, and did not say.
    Late,
    Refused,
    NoPlayers,
}

impl Trouble {
    /// In words. `who`: "the sound server". A command may have been done though nobody answered, a
    /// question may not.
    pub fn failed(&self, who: &str, is_command: bool) -> Failed {
        let what = match self {
            Self::Missing => "missing",
            Self::Late => "late",
            Self::Refused => "refused",
            Self::NoPlayers => "no_players",
        };
        let text = say("control", what, &[("who", who)]);
        if *self == Self::Late && is_command {
            Failed::uncertain(text)
        } else {
            Failed::new(text)
        }
    }
}

/// Runs it. Nobody ends it before its time: what it was told may be done already.
pub fn run(name: &str, args: &[&str], environment: &Environment) -> Result<String, Trouble> {
    let limits = Limits {
        time: FACTS.limits.control(),
        is_stopped: &|| false,
        output: ANSWER,
    };
    let ran = said(name, args, environment, &limits).map_err(|error| match error.kind() {
        io::ErrorKind::TimedOut => Trouble::Late,
        _ => Trouble::Missing,
    })?;
    if ran.done {
        return Ok(String::from_utf8_lossy(&ran.output).into_owned());
    }
    if String::from_utf8_lossy(&ran.errors).contains(NO_PLAYERS) {
        Err(Trouble::NoPlayers)
    } else {
        Err(Trouble::Refused)
    }
}
