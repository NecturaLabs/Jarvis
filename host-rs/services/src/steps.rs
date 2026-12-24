//! The single steps of an update. Each is one program that does what it should, or ends the update.

use std::{fmt, fs, io, path::Path, time::Duration};

use jarvis_program::pyjson::is_printable;
use serde_json::{Map, Value};

use crate::{
    Refused,
    builds::{NoBuild, Supply, find, runs},
    contract::{UPDATES, of_updates},
    lifecycle::{Audit, Talk},
    place::Place,
    python::reason,
    unfinished,
    ways::{Call, Ended, Ways},
};

/// Why an update did not go on.
#[derive(Debug, PartialEq, Eq)]
pub enum Trouble {
    /// Another update is made, or a request is answered. The timer tries again.
    Busy(String),
    Failed(String),
    /// A service that ran before the update does not run or answer since.
    NotRunning(String),
    /// The user stopped it.
    Stopped,
}

impl fmt::Display for Trouble {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Busy(why) | Self::Failed(why) | Self::NotRunning(why) => to.write_str(why),
            Self::Stopped => to.write_str(&of_updates("interrupted", &[])),
        }
    }
}

impl std::error::Error for Trouble {}

impl From<io::Error> for Trouble {
    fn from(why: io::Error) -> Self {
        Self::Failed(reason(&why))
    }
}

impl From<Refused> for Trouble {
    fn from(why: Refused) -> Self {
        Self::Failed(why.0)
    }
}

impl From<NoBuild> for Trouble {
    fn from(why: NoBuild) -> Self {
        Self::Failed(why.to_string())
    }
}

/// The contract's sentence `name` about these things, as the end of an update.
pub fn failed(name: &str, about: &[(&str, &str)]) -> Trouble {
    Trouble::Failed(of_updates(name, about))
}

/// What somebody else wrote, as it can be shown on a terminal: the subject of a commit, say, or what
/// a program printed. A mark stands for what would be an order to the terminal.
pub fn harmless(text: &str) -> String {
    let shown = |letter| match matches!(letter, '\n' | '\t') || is_printable(letter) {
        true => letter,
        false => char::REPLACEMENT_CHARACTER,
    };
    text.replace("\r\n", "\n").chars().map(shown).collect()
}

/// What the steps of an update are made with.
pub struct Steps<'a> {
    pub place: &'a Place,
    pub ways: &'a mut dyn Ways,
    pub talk: &'a mut dyn Talk,
    pub audit: Audit<'a>,
    /// Whether only what went wrong is said.
    pub quiet: bool,
}

impl Steps<'_> {
    /// What it means that a program was not run to its end.
    fn trouble(&self, why: String) -> Trouble {
        match self.ways.stopped() {
            true => Trouble::Stopped,
            false => Trouble::Failed(why),
        }
    }

    /// Does what puts things back. A stop that comes meanwhile counts once it is done.
    pub fn undisturbed<T>(&mut self, does: impl FnOnce(&mut Self) -> T) -> T {
        self.ways.undisturbed(true);
        let done = does(self);
        self.ways.undisturbed(false);
        done
    }

    fn run(&mut self, args: &[&str], within: &Path, seconds: u64) -> Result<Ended, Trouble> {
        let args: Vec<_> = args.iter().map(|arg| (*arg).to_owned()).collect();
        let call = Call::of(&args, within, Duration::from_secs(seconds));
        let ended = self.ways.run(&call);
        ended.map_err(|why| self.trouble(why))
    }

    /// Runs a program, and shows what it printed if it fails.
    fn done(
        &mut self,
        args: &[&str],
        within: &Path,
        seconds: u64,
        otherwise: impl FnOnce() -> Trouble,
    ) -> Result<(), Trouble> {
        let ended = self.run(args, within, seconds)?;
        if ended.code == 0 {
            return Ok(());
        }
        for text in [ended.out.trim_end(), ended.err.trim_end()] {
            if !text.is_empty() {
                self.talk.trouble(&harmless(text));
            }
        }
        Err(otherwise())
    }

    /// Runs `git` in the checkout `root`.
    pub fn git(&mut self, root: &Path, args: &[&str]) -> Result<Ended, Trouble> {
        let args = [&["git"], args].concat();
        self.run(&args, root, UPDATES.own.git_s)
    }

    /// What `git` prints. That it can read the checkout is taken for granted elsewhere.
    pub fn read_git(&mut self, root: &Path, args: &[&str]) -> Result<String, Trouble> {
        let ended = self.git(root, args)?;
        if ended.code != 0 {
            return Err(failed("git_unread", &[("what", args[0])]));
        }
        Ok(ended.out.trim().to_owned())
    }

    /// Has `git` change the checkout. `otherwise` names what is said when it cannot.
    pub fn change(&mut self, root: &Path, args: &[&str], otherwise: &str) -> Result<(), Trouble> {
        let args = [&["git"], args].concat();
        self.done(&args, root, UPDATES.own.git_s, || failed(otherwise, &[]))
    }

    pub fn systemctl(&mut self, within: &Path, args: &[&str]) -> Result<(), Trouble> {
        let all = [&["systemctl", "--user"], args].concat();
        let otherwise = || failed("systemd_failed", &[("what", args[0])]);
        self.done(&all, within, UPDATES.own.systemctl_s, otherwise)
    }

    /// What `systemctl show` says. `None` when it fails.
    pub fn shown(&mut self, within: &Path, args: &[&str]) -> Result<Option<String>, Trouble> {
        let args = [&["systemctl", "--user", "show"], args].concat();
        let ended = self.run(&args, within, UPDATES.own.systemctl_s)?;
        Ok((ended.code == 0).then(|| ended.out.trim().to_owned()))
    }

    /// Whether a unit runs or failed. One that starts or stops at this moment is an error, for what
    /// ran before the update is what runs after it.
    pub fn state(&mut self, within: &Path, unit: &str) -> Result<State, Trouble> {
        let args = ["--property=ActiveState", "--value", unit];
        match self.shown(within, &args)?.as_deref() {
            Some("active") => Ok(State::Active),
            Some("inactive") => Ok(State::Inactive),
            Some("failed") => Ok(State::Failed),
            _ => Err(failed("unit_unclear", &[("unit", unit)])),
        }
    }

    /// The unit's state. `None` while it starts or stops, or when systemd does not say.
    pub fn settled(&mut self, within: &Path, unit: &str) -> Option<State> {
        self.state(within, unit).ok()
    }

    /// Clears a failed start of a unit that may be starting or stopping.
    pub fn clear_failed(&mut self, within: &Path, unit: &str) -> Result<(), Trouble> {
        match self.settled(within, unit) {
            Some(State::Failed) => self.systemctl(within, &["reset-failed", unit]),
            _ => Ok(()),
        }
    }

    /// Clears a failed start, after which systemd refuses to start the unit.
    pub fn reset_if_failed(&mut self, within: &Path, unit: &str) -> Result<State, Trouble> {
        let state = self.state(within, unit)?;
        if state == State::Failed {
            self.systemctl(within, &["reset-failed", unit])?;
        }
        Ok(state)
    }

    /// Brings the Python environment of `root` to what its lock file says.
    pub fn sync(&mut self, root: &Path, uv: &str) -> Result<(), Trouble> {
        let args = [uv, "sync", "--locked"];
        self.done(&args, root, UPDATES.own.sync_s, || {
            failed("sync_failed", &[])
        })
    }

    /// Whether [`Steps::sync`] would change nothing. It looks, and gets nothing.
    pub fn is_synced(&mut self, root: &Path, uv: &str) -> Result<bool, Trouble> {
        let args = [uv, "sync", "--locked", "--check"];
        let ended = self.run(&args, root, UPDATES.own.sync_s)?;
        match ended.code {
            0 => Ok(true),
            1 => Ok(false),
            _ => {
                self.talk.trouble(&harmless(ended.err.trim_end()));
                Err(failed("sync_failed", &[]))
            }
        }
    }

    /// Has the Jarvis that is in the checkout now do one part of the update itself: `health` or
    /// `ready`.
    pub fn updated(&mut self, root: &Path, args: &[&str]) -> Result<(), Trouble> {
        let own = own_part(root);
        let all: Vec<_> = own
            .iter()
            .map(String::as_str)
            .chain(args.iter().copied())
            .collect();
        let otherwise = || failed("check_failed", &[("phase", args[0])]);
        self.done(&all, root, UPDATES.own.health_s, otherwise)
    }

    /// Has the updated Jarvis see that its Rust programs are there. It says itself what it does.
    /// Returns whether they are.
    pub fn programs(&mut self, root: &Path) -> Result<bool, Trouble> {
        let mut args = own_part(root).to_vec();
        args.push("programs".into());
        args.extend(self.quiet.then(|| "--quiet".into()));
        let call = Call::of(
            &args,
            root,
            Duration::from_secs(UPDATES.own.programs_s + UPDATES.own.health_s),
        );
        let code = self.ways.shown(&call);
        let code = code.map_err(|why| self.trouble(why))?;
        Ok(code == 0)
    }

    /// Tells the user, unless only what went wrong is said.
    pub fn say(&mut self, line: &str) {
        if !self.quiet {
            self.talk.say(line);
        }
    }

    /// Writes an event of an update to the audit log.
    pub fn note(&self, event: &str, about: &[(&str, &str)]) {
        let about = about.iter().map(|(name, value)| {
            let value: String = match *name {
                "error" => value.chars().take(200).collect(),
                _ => (*value).to_owned(),
            };
            ((*name).to_owned(), Value::from(value))
        });
        (self.audit)(event, about.collect::<Map<_, _>>());
    }

    /// Takes the note of this update away, which is done or undone.
    pub fn no_note(&mut self) {
        if let Err(why) = unfinished::remove(self.place) {
            let about = [("why", &*reason(&why))];
            self.talk.warn(&of_updates("note_stays", &about));
        }
    }

    pub fn no_programs(&mut self, why: &str) {
        self.talk
            .warn(&of_updates("programs_missing", &[("why", why)]));
        self.talk.warn(&of_updates("tried_again", &[]));
        self.note("host-programs", &[("result", "missing"), ("error", why)]);
    }
}

impl Ways for Steps<'_> {
    fn run(&mut self, call: &Call<'_>) -> Result<Ended, String> {
        self.ways.run(call)
    }

    fn stopped(&self) -> bool {
        self.ways.stopped()
    }
}

impl Supply for Steps<'_> {
    fn say(&mut self, line: &str) {
        Steps::say(self, line);
    }

    fn warn(&mut self, line: &str) {
        self.talk.warn(line);
        self.note("host-programs", &[("result", "refused"), ("error", line)]);
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum State {
    Active,
    Inactive,
    Failed,
}

/// How the Jarvis that is in `root` now is started for its part of an update.
///
/// An update that was cut short may go back to a version whose Python did this. The contract of that
/// version has the line for it. This goes with Python's `finish_update`, one release after 1.0.
fn own_part(root: &Path) -> [String; 3] {
    let there = |path: &str| root.join(path).to_string_lossy().into_owned();
    let facts = fs::read(root.join("contracts/updates.json")).ok();
    let facts = facts.and_then(|facts| serde_json::from_slice::<Value>(&facts).ok());
    match facts
        .as_ref()
        .and_then(|facts| facts["own"]["updated"].as_str())
    {
        Some(python) => [there(".venv/bin/python"), "-c".into(), python.into()],
        None => [
            there("host-rs/target/release/jarvis-ctl"),
            "finish".into(),
            there(".venv"),
        ],
    }
}

/// The `uv` that brings the environment up to date: the first in `PATH`, else the user's own.
///
/// # Errors
///
/// There is none.
pub fn uv(place: &Place) -> Result<String, Trouble> {
    let own = || Some(place.folders.home.join(".local/bin/uv")).filter(|path| runs(path));
    let found = find("uv", place).or_else(own);
    let found = found.map(std::path::absolute).transpose()?;
    let found = found.and_then(|path| path.to_str().map(str::to_owned));
    found.ok_or_else(|| failed("no_uv", &[]))
}
