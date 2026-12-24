//! Stopping one process: the one that was listed, or none.
//!
//! It is held by a pidfd first and checked while it is held, so that the signal can never reach another
//! process which got the number of one that has ended.

use std::{
    os::fd::OwnedFd,
    time::{Duration, Instant},
};

use jarvis_system::until::Until;
use jarvis_tools_desktop::{entries::Programs, game, windows::Identity};
use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    io::Errno,
    process::{Pid, PidfdFlags, Signal, pidfd_open, pidfd_send_signal},
};
use serde::{Deserialize, Serialize};

use crate::{
    Place,
    facts::{FACTS, say},
    names::printable,
    protected::Protection,
    table::{Process, Table},
    windows::{self, Window},
};

/// The process as the user was shown it. Its number alone may be another's by now.
#[derive(Deserialize)]
pub struct Listed {
    pid: u32,
    program: String,
    started: u64,
    /// The request was heard in PC audio. It closes only windows that such requests opened.
    foreign: bool,
    opened: Vec<Identity>,
}

#[derive(Deserialize)]
pub struct Asked {
    #[serde(flatten)]
    listed: Listed,
    /// Ends it at once, where it would be asked to end.
    force: bool,
    /// Until when it may be told. Without it, it is too late.
    #[serde(default)]
    until: Until,
}

#[derive(Serialize)]
pub struct Stopped {
    /// False while it still runs, some seconds after it was asked to end.
    ended: bool,
}

/// Why a process is not stopped. None was, then.
#[derive(Debug, Serialize)]
pub struct Failed {
    kind: Kind,
    text: String,
    note: String,
    origin: Origin,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "lowercase")]
enum Kind {
    /// It could not be done.
    Operation,
    /// It may not be done.
    Refused,
}

/// Whose words a text holds: only Jarvis's, or a program's name as well.
#[derive(Debug, Serialize)]
#[serde(rename_all = "snake_case")]
enum Origin {
    ToolStatus,
    Process,
}

impl Failed {
    fn new(what: &str, listed: &Listed, note: &str) -> Self {
        let pid = listed.pid.to_string();
        let named = [("pid", pid.as_str()), ("program", &listed.program)];
        Self {
            kind: Kind::Operation,
            text: say("stop", what, &named),
            note: match note {
                "" => String::new(),
                note => say("stop", note, &[]),
            },
            origin: Origin::Process,
        }
    }
}

/// Whether it is still the process that was listed, and one that may be stopped with its windows.
pub fn check(listed: &Listed, place: &Place) -> Result<(), Failed> {
    let table = Table::read_in_time(&place.processes);
    let same = |found: &&_| is_listed(found, listed, &table);
    let Some(process) = table.get(listed.pid).filter(same) else {
        return Err(Failed::new("another", listed, "nothing"));
    };
    if let Some(why) = Protection::new(&table, place.user, &place.own()).of(process) {
        let with = [("pid", &*listed.pid.to_string()), ("why", why)];
        return Err(Failed {
            kind: Kind::Refused,
            text: say("stop", "never", &with),
            note: String::new(),
            origin: Origin::ToolStatus,
        });
    }
    // After the processes, so that each window has its process there.
    let Some(windows) = windows::read(place.socket.as_deref()) else {
        return Err(Failed::new("no_windows", listed, "tell"));
    };
    if listed.foreign {
        spare_not_opened(listed, &table, &windows)?;
    }
    spare_game(listed, &table, &windows, place)
}

/// Stops for PC audio nothing with a window that was not opened from PC audio: all of its windows
/// close with it.
///
/// Those of its children count, and those of their sessions: what a script started and left has another
/// parent, and still ends with its terminal. So does a window of no known process, which could be its.
fn spare_not_opened(listed: &Listed, table: &Table, windows: &[Window]) -> Result<(), Failed> {
    let is_its = |pid| pid == listed.pid || table.chain(pid).contains(&listed.pid);
    let closes = |window: &&Window| {
        let process = u32::try_from(window.process).ok();
        let process = process.and_then(|pid| table.get(pid));
        process.is_none_or(|process| is_its(process.pid) || is_its(process.session))
    };
    let mut closing = windows.iter().filter(closes);
    if closing.all(|window| listed.opened.contains(&window.identity)) {
        return Ok(());
    }
    Err(Failed {
        kind: Kind::Refused,
        origin: Origin::ToolStatus,
        ..Failed::new("not_opened", listed, "")
    })
}

fn is_listed(process: &Process, listed: &Listed, table: &Table) -> bool {
    process.started == listed.started && table.program(process) == listed.program
}

/// Stops no program with a window beside another program's fullscreen one: a game can crash when the
/// windows around it change. The fullscreen program itself may be stopped.
///
/// What is not known rules nothing out: a window on no named workspace.
fn spare_game(
    listed: &Listed,
    table: &Table,
    windows: &[Window],
    place: &Place,
) -> Result<(), Failed> {
    let programs = Programs::new(&place.entries);
    let (own, others): (Vec<&Window>, Vec<_>) = windows.iter().partition(|window| {
        let process = u32::try_from(window.process);
        process.is_ok_and(|pid| pid == listed.pid || table.chain(pid).contains(&listed.pid))
    });
    let games: Vec<_> = others
        .into_iter()
        .filter(|other| other.fullscreen && game::may_be(&other.class, other.game, &programs))
        .collect();
    let game = own
        .iter()
        .find_map(|window| games.iter().find(|game| window.may_share_with(game)));
    let Some(game) = game else {
        return Ok(());
    };
    let name = match printable(&game.class, FACTS.limits.game) {
        name if name.is_empty() => say("stop", "window", &[]),
        name => name,
    };
    let with = [("program", listed.program.as_str()), ("game", &name)];
    Err(Failed {
        kind: Kind::Refused,
        text: say("stop", "beside_game", &with),
        ..Failed::new("beside_game", listed, "tell")
    })
}

/// Tells the process to end, and waits some seconds for that.
pub fn stop(asked: &Asked, place: &Place) -> Result<Stopped, Failed> {
    let listed = &asked.listed;
    let ended = |failed: Errno| match failed {
        Errno::SRCH => Failed::new("ended_before", listed, ""),
        _ => Failed::new("unreached", listed, "tell"),
    };
    let pid = i32::try_from(listed.pid).ok().and_then(Pid::from_raw);
    let pid = pid.ok_or_else(|| ended(Errno::SRCH))?;
    let held = pidfd_open(pid, PidfdFlags::empty()).map_err(ended)?;
    check(listed, place)?;
    if asked.until.is_over() {
        return Err(Failed::new("late", listed, "nothing"));
    }
    let signal = if asked.force {
        Signal::KILL
    } else {
        Signal::TERM
    };
    pidfd_send_signal(&held, signal).map_err(ended)?;
    let within = Duration::from_secs_f64(FACTS.limits.stop_wait_s);
    Ok(Stopped {
        ended: has_ended(&held, within),
    })
}

/// Whether the process ends in that time: what holds it can be read then.
fn has_ended(held: &OwnedFd, within: Duration) -> bool {
    let until = Instant::now() + within;
    loop {
        let left = until.saturating_duration_since(Instant::now());
        let left = Timespec::try_from(left).ok();
        match poll(&mut [PollFd::new(held, PollFlags::IN)], left.as_ref()) {
            Err(Errno::INTR) => {}
            found => return found.is_ok_and(|ready| ready > 0),
        }
    }
}
