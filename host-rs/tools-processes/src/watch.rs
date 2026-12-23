//! One look for `pc_watch`: at a process, at a window or at what is on the screen, compared with the look
//! before it.
//!
//! The voice service keeps the list of watches, asks the model what a picture shows and chooses when to speak.
//! It hands each look what the last one left, so nothing is kept here.

use std::{collections::HashMap, io, path::Path, time::Duration};

use base64::{Engine as _, engine::general_purpose::STANDARD};
use jarvis_system::{scope::Stop, until::Until};
use jarvis_tools_desktop::{
    screenshot::{self, View},
    windows::{Desktop, Identity, Window},
};
use serde::{Deserialize, Serialize};
use sha2::{Digest as _, Sha256};

use crate::{
    Place,
    bounded::within,
    facts::{FACTS, say},
    table::{self, Process, Table},
};

/// What a picture is taken with.
#[derive(Clone, Deserialize)]
pub struct Setting {
    environment: HashMap<String, String>,
    /// How large one may be, in bytes.
    largest: u64,
    /// Seconds of the clock that stands still while the PC sleeps: only those count for a freeze.
    awake: f64,
}

#[derive(Clone, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Watched {
    /// The process alone, without a picture.
    Process,
    Screen,
    Workspace(String),
    Window(Identity),
}

#[derive(Deserialize)]
pub struct Asked {
    of: Watched,
    /// The process that is watched, or whose window is.
    process: Option<Listed>,
    wait: Wait,
    /// What is known of its pictures, when it is watched for a freeze.
    freeze: Option<Freeze>,
    /// Whether the model is to look for something in its pictures, and whether it is to do so now.
    has_condition: bool,
    judged: bool,
    /// Whether the model can see.
    sees: bool,
    /// The picture that it judged last.
    frame: String,
}

/// A process as it was listed. Its number alone may be another's by now.
#[derive(Clone, Copy, Deserialize)]
struct Listed {
    pid: u32,
    started: u64,
}

/// How a process was at the last look.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize)]
struct Wait {
    trouble: Option<Trouble>,
    /// Since when it waits for a disk or a device, and at how many looks in a row it did. 0: it does not.
    since: f64,
    looks: u32,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Trouble {
    /// By a signal, or held by a debugger.
    Stopped,
    /// It has waited for a disk or a device for long, at every look.
    Stuck,
}

/// What is new of a process since the last look.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Change {
    Ended,
    Stopped,
    Stuck,
    Running,
}

/// How long the pictures of a window have been the same.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
struct Freeze {
    frame: String,
    /// How often they changed, as far as it counts, and how many in a row were the same.
    changes: u32,
    identical: u32,
    /// The seconds and the ticks of its process over these.
    elapsed: f64,
    ticks: u64,
    /// When the last one was taken, and the ticks of the process by then.
    last: Option<(f64, u64)>,
    alarmed: bool,
    /// What was said of its process explains it already.
    explained: bool,
}

#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Moves {
    Frozen,
    Moving,
}

#[derive(Debug, Serialize)]
pub struct Look {
    wait: Wait,
    change: Option<Change>,
    /// How long the process has waited, when it is stuck.
    waited: f64,
    /// Its window is closed, or another program's by now.
    gone: bool,
    freeze: Option<Freeze>,
    /// Whether this look compared a picture for the freeze.
    compared: bool,
    moves: Option<Moves>,
    /// The picture that was taken, by its hash. Empty without one.
    frame: String,
    /// The picture itself, when the model has not judged it yet.
    picture: Option<String>,
    /// Why the look did not get to its end.
    failed: Option<String>,
}

pub fn look(asked: Asked, setting: &Setting, place: &Place, stop: &Stop) -> Look {
    let mut look = Look {
        wait: asked.wait,
        change: None,
        waited: 0.0,
        gone: false,
        freeze: asked.freeze.clone(),
        compared: false,
        moves: None,
        frame: String::new(),
        picture: None,
        failed: None,
    };
    if let Err(why) = look.at(&asked, setting, place, stop) {
        look.failed = Some(why);
    }
    look
}

impl Look {
    fn at(
        &mut self,
        asked: &Asked,
        setting: &Setting,
        place: &Place,
        stop: &Stop,
    ) -> Result<(), String> {
        let mut ticks = 0;
        if let Some(listed) = asked.process {
            let found = process(listed, place).inspect_err(|_| {
                (self.wait.since, self.wait.looks) = (0.0, 0); // nobody saw it wait this time
            })?;
            ticks = found.as_ref().map_or(0, |process| process.used);
            self.follow(found.as_ref(), setting.awake);
            if self.change == Some(Change::Ended) {
                return Ok(());
            }
            if let (Some(_), Some(freeze)) = (self.wait.trouble, &mut self.freeze) {
                freeze.explained = true;
            }
            if self.change.is_some() && !asked.has_condition {
                self.pause();
                return Ok(());
            }
        }
        if matches!(asked.of, Watched::Process) {
            return Ok(());
        }
        let compares =
            self.freeze.is_some() && self.change.is_none() && self.wait.trouble.is_none();
        let mut window = None;
        let mut is_shown = false;
        if let Watched::Window(listed) = &asked.of {
            let Some((found, shown)) = find(listed, compares, place)? else {
                self.gone = true;
                return Ok(());
            };
            (window, is_shown) = (Some(found), shown);
        }
        let compares = compares && is_shown;
        if !compares {
            self.pause();
            if !asked.judged {
                return Ok(());
            }
        }
        if asked.judged && !asked.sees {
            return Err(said("reader_off"));
        }
        let picture = picture(asked.of.clone(), window, setting, place, stop)?;
        self.frame = Sha256::digest(&picture)
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect();
        if let Some(freeze) = self.freeze.as_mut().filter(|_| compares) {
            self.moves = freeze.observe(&self.frame, setting.awake, ticks, place.ticks);
            self.compared = true;
        }
        if asked.judged && self.frame != asked.frame {
            self.picture = Some(STANDARD.encode(picture));
        }
        Ok(())
    }

    /// Finds out what is new of the process. `awake` is the time now: a PC that sleeps waits for no disk.
    fn follow(&mut self, process: Option<&Process>, awake: f64) {
        let facts = &FACTS.watch;
        let state = process.map_or("X", Process::condition);
        if ["Z", "X", "x"].contains(&state) {
            self.change = Some(Change::Ended);
            return;
        }
        let wait = &mut self.wait;
        let before = wait.trouble;
        wait.trouble = if state == "D" {
            if wait.since == 0.0 {
                wait.since = awake;
            }
            wait.looks = wait.looks.saturating_add(1);
            self.waited = awake - wait.since;
            // Two looks prove no wait between them. One that was stopped and waits now was resumed.
            let is_long = self.waited >= facts.stuck_s && wait.looks >= facts.stuck_checks;
            (is_long || before == Some(Trouble::Stuck)).then_some(Trouble::Stuck)
        } else {
            (wait.since, wait.looks) = (0.0, 0);
            ["T", "t"].contains(&state).then_some(Trouble::Stopped)
        };
        if wait.trouble != before {
            self.change = Some(match wait.trouble {
                Some(Trouble::Stopped) => Change::Stopped,
                Some(Trouble::Stuck) => Change::Stuck,
                None => Change::Running,
            });
        }
    }

    /// The time until the next picture is not part of a freeze: nobody saw this one.
    fn pause(&mut self) {
        if let Some(freeze) = &mut self.freeze {
            freeze.last = None;
        }
    }
}

impl Freeze {
    /// Takes in the newest picture, and says when it has just been the same for too long, or moves again.
    #[expect(
        clippy::cast_precision_loss,
        reason = "no process runs for so many ticks"
    )]
    fn observe(&mut self, frame: &str, now: f64, ticks: u64, per_second: f64) -> Option<Moves> {
        let facts = &FACTS.watch;
        let before = self.last.replace((now, ticks));
        if self.frame != frame {
            if !self.frame.is_empty() {
                self.changes = (self.changes + 1).min(facts.freeze_changes);
            }
            let was_alarmed = self.alarmed;
            *self = Self {
                frame: frame.to_owned(),
                changes: self.changes,
                last: self.last,
                ..Self::default()
            };
            return was_alarmed.then_some(Moves::Moving);
        }
        self.identical = self.identical.saturating_add(1);
        if let Some((then, used)) = before {
            self.elapsed += (now - then).max(0.0);
            self.ticks += ticks.saturating_sub(used);
        }
        if self.alarmed || self.explained || self.changes < facts.freeze_changes {
            return None;
        }
        let is_idle = (self.ticks as f64) < self.elapsed * (facts.freeze_cpu * per_second);
        let is_frozen = self.elapsed >= facts.freeze_long_s
            || (self.elapsed >= facts.freeze_s && self.identical >= facts.freeze_checks && is_idle);
        is_frozen.then(|| {
            self.alarmed = true;
            self.changes = 0;
            Moves::Frozen
        })
    }
}

fn said(what: &str) -> String {
    say("watch", what, &[])
}

/// The process as it was listed, or nothing once it is gone. An error says nothing about whether it runs.
fn process(listed: Listed, place: &Place) -> Result<Option<Process>, String> {
    let hangs = || said("process_hangs");
    let Listed { pid, started } = listed;
    let found = of_process(pid, place, table::now).ok_or_else(hangs)?;
    let found = found.map_err(|_| hangs())?;
    Ok(found.filter(|process| process.started == started))
}

fn of_process<T: Send + 'static>(
    pid: u32,
    place: &Place,
    read: impl FnOnce(&Path, u32) -> io::Result<T> + Send + 'static,
) -> Option<io::Result<T>> {
    let folder = place.processes.clone();
    let time = Duration::from_secs_f64(FACTS.watch.process_s);
    within(format!("process {pid}"), time, move || read(&folder, pid))
}

/// The window as it is now, and whether it is on screen, which is looked at only for a freeze. Nothing once it
/// is closed.
fn find(
    listed: &Identity,
    looks_at_screens: bool,
    place: &Place,
) -> Result<Option<(Window, bool)>, String> {
    let (listed, socket) = (listed.clone(), place.socket.clone());
    let time = Duration::from_secs_f64(FACTS.watch.windows_s);
    let found = within("windows", time, move || {
        let desktop = Desktop {
            socket: socket.as_deref(),
        };
        let mut windows = desktop.windows()?.into_iter();
        let Some(window) = windows.find(|window| window.identity() == listed) else {
            return Ok(None);
        };
        let is_shown = looks_at_screens && window.is_shown(&desktop.monitors()?);
        Ok(Some((window, is_shown)))
    });
    let found = found.unwrap_or_else(|| Err(said("windows_hang").into()));
    found.map_err(|failed: screenshot::Why| failed.0)
}

fn picture(
    of: Watched,
    window: Option<Window>,
    setting: &Setting,
    place: &Place,
    stop: &Stop,
) -> Result<Vec<u8>, String> {
    // What the program that takes it needs to end, once it is told to.
    const END: Duration = Duration::from_secs(1);
    let time = Duration::from_secs_f64(FACTS.watch.picture_s);
    let (setting, socket, stop) = (setting.clone(), place.socket.clone(), stop.clone());
    let taken = within("picture", time + END, move || {
        let desktop = Desktop {
            socket: socket.as_deref(),
        };
        let view = match (&of, &window) {
            (Watched::Workspace(workspace), _) => View::Workspace(workspace),
            (_, Some(window)) => View::Window(window),
            _ => View::Screen,
        };
        let (environment, largest) = (&setting.environment, setting.largest);
        let is_stopped = || stop.is_set();
        let until = Until::after(time);
        screenshot::look(&view, &desktop, environment, largest, until, &is_stopped)
    });
    let taken = taken.unwrap_or_else(|| Err(said("picture_hangs").into()));
    taken.map_err(|failed: screenshot::Why| failed.0)
}

/// What a watch is to be set on.
#[derive(Deserialize)]
pub struct Wanted {
    window: Option<Identity>,
    pid: Option<u32>,
}

#[derive(Serialize)]
pub struct Target {
    /// The window as it is now, or nothing when it is closed.
    window: Option<Window>,
    process: Option<Named>,
}

#[derive(Serialize)]
struct Named {
    program: String,
    started: u64,
    /// Whether it is the user's own.
    own: bool,
}

/// Looks at what a watch is to be set on. An error says why the windows are not known.
pub fn target(wanted: &Wanted, place: &Place) -> Result<Target, String> {
    let window = match &wanted.window {
        Some(listed) => find(listed, false, place)?.map(|(window, _)| window),
        None => None,
    };
    let user = place.user;
    let named = move |folder: &Path, pid| {
        let table = Table::of(folder, pid);
        // One that has ended keeps its number until its parent asks for it.
        let runs = |process: &&Process| !matches!(process.condition(), "Z" | "X" | "x");
        let named = table.get(pid).filter(runs).map(|process| Named {
            program: table.program(process),
            started: process.started,
            own: process.is_of(user),
        });
        Ok(named)
    };
    let process = match wanted.pid.map(|pid| of_process(pid, place, named)) {
        // Then nobody knows whether it runs.
        Some(None | Some(Err(_))) => return Err(said("process_hangs")),
        Some(Some(Ok(process))) => process,
        None => None,
    };
    Ok(Target { window, process })
}
