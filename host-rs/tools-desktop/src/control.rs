//! `wpctl` and `playerctl`: a short command to a server that runs already, and its answer.

use std::io;

use crate::{
    facts::{FACTS, say},
    failed::Failed,
    going::Going,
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
    /// Nobody waits for the answer any more.
    Stopped,
}

impl Trouble {
    /// In words. `about`: "volume" or "media". A command may have been done though nobody answered, a
    /// question may not.
    pub fn failed(&self, about: &str, is_command: bool) -> Failed {
        let what = match self {
            Self::Missing => "missing",
            Self::Late => "late",
            Self::Refused => "refused",
            Self::NoPlayers => "no_players",
            Self::Stopped => return Failed::stopped(say(about, "stopped", &[])),
        };
        let who = if about == "volume" {
            "sound"
        } else {
            "players"
        };
        let text = say("control", what, &[("who", &say("control", who, &[]))]);
        if *self == Self::Late && is_command {
            Failed::uncertain(text)
        } else {
            Failed::new(text)
        }
    }
}

/// Has it do something. Nobody ends it before its time: what it was told may be done already.
pub fn run(name: &str, args: &[&str], environment: &Environment) -> Result<String, Trouble> {
    answered(name, args, environment, &|| false)
}

/// Asks it something, for as long as somebody waits for the answer.
pub fn ask(
    name: &str,
    args: &[&str],
    environment: &Environment,
    going: &Going,
) -> Result<String, Trouble> {
    answered(name, args, environment, &|| going.is_stopped())
}

fn answered(
    name: &str,
    args: &[&str],
    environment: &Environment,
    is_stopped: &dyn Fn() -> bool,
) -> Result<String, Trouble> {
    let limits = Limits {
        time: FACTS.limits.control(),
        is_stopped,
        output: ANSWER,
    };
    let ran = said(name, args, environment, &limits).map_err(|error| match error.kind() {
        io::ErrorKind::TimedOut => Trouble::Late,
        io::ErrorKind::Interrupted => Trouble::Stopped,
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
