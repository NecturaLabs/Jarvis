//! The user's systemd, through `systemctl --user`.

use std::{
    io::{self, Read as _},
    os::unix::process::CommandExt as _,
    path::Path,
    process::{Child, Command, ExitStatus, Stdio},
    thread,
    time::{Duration, Instant, SystemTime},
};

use jiff::{civil::DateTime, tz::TimeZone};
use rustix::event::{PollFd, PollFlags, Timespec, poll};

use crate::{
    contract::said,
    lifecycle::Talk,
    place::Place,
    python::trouble,
    units::{JARVIS, SPEECH},
};

/// For a start or a stop. The model server takes up to 45 seconds to stop.
const CHANGE: Duration = Duration::from_secs(120);
/// For a question.
const ASK: Duration = Duration::from_secs(10);
const NO_TIME: Timespec = Timespec {
    tv_sec: 0,
    tv_nsec: 0,
};

pub struct Systemd<'a> {
    pub place: &'a Place,
}

/// Why a unit does not run.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Down {
    /// Somebody stopped it, or never started it. One that did not end in time when it was stopped, and
    /// was killed, was stopped too: systemd calls it failed.
    TurnedOff,
    /// It failed, or a condition of its own kept it from its last start.
    ByItself,
}

pub(crate) fn has_speech(place: &Place) -> bool {
    Path::new(&format!("{}/{SPEECH}", place.unit_folder())).is_file()
}

/// What `systemctl` is told to `start` or `restart` the voice service and nothing more.
///
/// Its unit wants the model server, so a plain start or restart would load a model that is off.
/// Without what the unit wants, a start has to name its speech process: in the same call, for it
/// stops at once while nobody needs it. A restart finds that process running and leaves it.
pub(crate) fn voice_job(place: &Place, verb: &'static str, model_runs: bool) -> Vec<&'static str> {
    let mut args = vec![verb, JARVIS];
    if !model_runs {
        args.extend((verb == "start" && has_speech(place)).then_some(SPEECH));
        args.push("--job-mode=ignore-requirements");
    }
    args
}

impl Systemd<'_> {
    fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new("systemctl");
        command.arg("--user").args(args);
        command.env("PATH", &self.place.search);
        // Ctrl+C reaches every program of the terminal's group. Whether what was asked of systemd is
        // done must not hang on that.
        command.process_group(0);
        command
    }

    /// Runs `systemctl` with `args` and returns its exit code. What it prints is seen. One that
    /// does not end is given up, and one that cannot be started counts as failed: both are said.
    pub fn run(&self, args: &[&str], talk: &mut dyn Talk) -> i32 {
        let started = self.command(args).stdin(Stdio::null()).spawn();
        match started.and_then(|child| within(child, CHANGE)) {
            Ok(Some(status)) => status.code().unwrap_or(1),
            Ok(None) => {
                let seconds = CHANGE.as_secs().to_string();
                let about = [("args", args.join(" ")), ("seconds", seconds)];
                talk.say(&said("systemctl_slow", &about));
                1
            }
            Err(error) => {
                let why = trouble(&error, "systemctl");
                talk.warn(&said("no_systemctl", &[("why", why)]));
                1
            }
        }
    }

    /// Runs `systemctl` with `args`, for a setup: whether it did it, or why it could not be asked,
    /// as Python says it. What it prints is seen if it `is_seen`.
    pub fn tried(&self, args: &[&str], is_seen: bool) -> Result<bool, String> {
        let mut command = self.command(args);
        command.stdin(Stdio::null());
        if !is_seen {
            command.stdout(Stdio::null()).stderr(Stdio::null());
        }
        let ended = command.spawn().and_then(|child| within(child, CHANGE));
        match ended.map_err(|error| trouble(&error, "systemctl"))? {
            Some(status) => Ok(status.success()),
            None => {
                let words = [&["systemctl", "--user"], args].concat().join("', '");
                let seconds = CHANGE.as_secs();
                Err(format!(
                    "Command '['{words}']' timed out after {seconds}.0 seconds"
                ))
            }
        }
    }

    /// What `systemctl` prints. `None` when it takes too long or cannot be started.
    fn asked(&self, args: &[&str]) -> Option<String> {
        printed(&mut self.command(args), ASK).map(|(_, text)| text)
    }

    /// The state of a unit, such as `active`. `unknown` when it cannot be told.
    pub fn state(&self, unit: &str) -> String {
        let said = self.asked(&["is-active", unit]).unwrap_or_default();
        match said.trim() {
            "" => "unknown".into(),
            state => state.into(),
        }
    }

    pub fn runs(&self, unit: &str) -> bool {
        matches!(&*self.state(unit), "active" | "activating" | "reloading")
    }

    /// Why the unit does not run. `None` while it runs or is being stopped, and when systemd does not
    /// say.
    pub fn down(&self, unit: &str) -> Option<Down> {
        let shown = "--property=LoadState,ActiveState,Result,ConditionResult,\
                     ConditionTimestampMonotonic";
        let said = printed(&mut self.command(&["show", shown, unit]), ASK);
        let (_, said) = said.filter(|(status, _)| status.success())?;
        let is = |what: &str| said.lines().any(|line| line == what);
        // systemd forgets a stopped unit that nothing needs, and then shows a check at the time 0.
        let refused = is("ConditionResult=no") && !is("ConditionTimestampMonotonic=0");
        let (inactive, failed) = (is("ActiveState=inactive"), is("ActiveState=failed"));
        if !is("LoadState=loaded") || !(inactive || failed) {
            return None;
        }
        let stopped = (inactive && !refused) || (failed && is("Result=timeout"));
        Some(if stopped {
            Down::TurnedOff
        } else {
            Down::ByItself
        })
    }

    /// Whether a unit was stopped, or never started, by whoever decides about it. One that is not
    /// there, that its own check kept from starting, or that systemd does not tell of, was not.
    pub fn turned_off(&self, unit: &str) -> bool {
        self.down(unit) == Some(Down::TurnedOff)
    }

    /// Clears the failed state of those units that are in it. Such a unit refuses to start once it
    /// reached its limit of starts. Only those: systemd forgets a unit that is stopped and needed
    /// by none, and complains when asked to reset it.
    pub fn reset_failed(&self, units: &[&str], talk: &mut dyn Talk) {
        let failed = units.iter().filter(|unit| self.state(unit) == "failed");
        let args: Vec<_> = ["reset-failed"]
            .into_iter()
            .chain(failed.copied())
            .collect();
        if args.len() > 1 {
            self.run(&args, talk);
        }
    }

    /// When a unit last became active, to the microsecond. `None` when it is not active.
    ///
    /// Whole seconds are not enough: setup writes the server's files and starts it within one.
    pub fn started(&self, unit: &str) -> Option<SystemTime> {
        let since = self.asked(&[
            "show",
            unit,
            "-p",
            "ActiveEnterTimestamp",
            "--timestamp=us+utc",
            "--value",
        ])?;
        (self.state(unit) == "active").then_some(())?;
        moment(since.trim())
    }
}

/// A time as `systemctl show --timestamp=us+utc` writes it.
pub(crate) fn moment(text: &str) -> Option<SystemTime> {
    let text = text.strip_suffix(" UTC")?;
    let time = DateTime::strptime("%a %Y-%m-%d %H:%M:%S%.f", text).ok()?;
    TimeZone::UTC.to_timestamp(time).ok()?.try_into().ok()
}

/// Waits for a program to end. One that takes longer is stopped and gives `None`.
fn within(mut child: Child, most: Duration) -> io::Result<Option<ExitStatus>> {
    let until = Instant::now() + most;
    let mut pause = Duration::from_millis(1);
    loop {
        if let Some(status) = child.try_wait()? {
            return Ok(Some(status));
        }
        if Instant::now() >= until {
            child.kill()?;
            child.wait()?;
            return Ok(None);
        }
        thread::sleep(pause);
        pause = (pause * 2).min(Duration::from_millis(20));
    }
}

/// Runs a program that prints a few words, and returns how it ended with them. `None` when it takes
/// longer than `most` or cannot be started.
pub(crate) fn printed(command: &mut Command, most: Duration) -> Option<(ExitStatus, String)> {
    command.stdin(Stdio::null()).stderr(Stdio::null());
    let mut child = command.stdout(Stdio::piped()).spawn().ok()?;
    // The pipe holds a few words until they are read.
    let mut out = child.stdout.take()?;
    let status = within(child, most).ok()??;
    // All it printed is there now. What it started may hold the pipe open and is not waited for.
    let mut text = Vec::new();
    let mut some = [0; 4096];
    while poll(&mut [PollFd::new(&out, PollFlags::IN)], Some(&NO_TIME)).ok()? > 0 {
        match out.read(&mut some).ok()? {
            0 => break,
            read => text.extend_from_slice(&some[..read]),
        }
    }
    Some((status, String::from_utf8(text).ok()?))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_time_is_read_to_the_microsecond() {
        let read = moment("Tue 2026-12-22 20:19:31.123456 UTC").unwrap();
        let since = read.duration_since(SystemTime::UNIX_EPOCH).unwrap();
        assert_eq!(since, Duration::from_micros(1_797_970_771_123_456));
        // A unit that never ran has none.
        for text in ["", "n/a", "Tue 2026-12-22 20:19:31.123456 CET"] {
            assert_eq!(moment(text), None);
        }
    }

    #[test]
    fn what_a_program_leaves_running_is_not_waited_for() {
        let mut command = Command::new("/bin/sh");
        command.args(["-c", "sleep 30 & echo active"]);
        let began = Instant::now();
        let (status, text) = printed(&mut command, ASK).unwrap();
        assert!(status.success());
        assert_eq!(text, "active\n");
        assert!(began.elapsed() < Duration::from_secs(20));
    }

    #[test]
    fn a_program_that_does_not_end_is_stopped() {
        let sleep = |seconds: &str| Command::new("/bin/sleep").arg(seconds).spawn().unwrap();
        let most = Duration::from_millis(50);
        assert!(within(sleep("60"), most).unwrap().is_none());
        assert!(within(sleep("0"), ASK).unwrap().unwrap().success());
    }
}
