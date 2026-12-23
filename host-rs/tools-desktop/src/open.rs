//! `open_app`: one program, on the workspace that the user chose, and no other.
//!
//! Hyprland starts it, so that it opens there without taking the focus. Then the windows are read until
//! one of the program's shows, it is moved if it landed elsewhere, and it is said where it is only once
//! it was seen there. A window that was open before is never moved, and nothing opens beside a
//! fullscreen game, which can crash of it.

use std::{
    collections::{BTreeMap, BTreeSet},
    path::PathBuf,
    thread,
    time::{Duration, Instant},
};

use fancy_regex::{Regex, RegexBuilder};
use jarvis_system::until::Until;
use rustix::{
    param::clock_ticks_per_second,
    time::{ClockId, clock_gettime},
};
use serde::{Deserialize, Serialize};

use crate::{
    caller::{Caller, may_act},
    entries::{Program, Programs},
    facts::{FACTS, say},
    failed::Failed,
    going::{Going, Over},
    hyprland::{Start, quoted},
    names::{Known, Named, is_steam},
    shell::joined,
    windows::{Desktop, Identity, Placed, at, sent_to},
};

/// How long after the start its windows may be moved, more than it takes to wait for them.
const MOVING: Duration = Duration::from_secs(25);

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    app: String,
    #[serde(rename = "where")]
    place: Option<String>,
}

#[derive(Deserialize)]
pub struct Setting {
    caller: Option<Caller>,
    /// The programs of the settings, by name.
    apps: BTreeMap<String, Program>,
    /// Whether the installed programs may be opened too.
    installed: bool,
    /// What the user said, to tell a game that they named from the Steam client.
    words: String,
    /// Until when it may be started.
    #[serde(default)]
    pub until: Until,
}

/// What Jarvis has the model read before it opens the Steam client: it may be that a game was meant.
#[derive(Debug, Serialize)]
pub struct Checked {
    nudge: Option<Nudge>,
}

#[derive(Debug, Serialize)]
struct Nudge {
    text: String,
    note: String,
}

#[derive(Debug, Serialize)]
pub struct Opened {
    text: String,
    note: String,
    /// What is said aloud, or nothing.
    spoken: String,
    /// Not all went well. The program was started all the same.
    ok: bool,
    /// The text holds a program's own words.
    outside: bool,
    /// The windows that it opened, seen where they belong.
    opened: Vec<Identity>,
    /// When it was started, in clock ticks since the PC was. A process from before is not its own.
    since: u64,
}

/// Says whether the program may be opened, before anything is.
pub fn check(
    asked: &Asked,
    setting: &Setting,
    look: &dyn Fn() -> BTreeMap<String, Program>,
) -> Result<Checked, Failed> {
    may_act(setting.caller.as_ref(), &say("open", "action", &[]))?;
    let known = known(setting, look);
    let named = known.find(&asked.app)?;
    let nudge = known.game_meant(named.program, &setting.words);
    Ok(Checked {
        nudge: nudge.map(|name| Nudge {
            text: say("open", "game_meant", &[("name", name)]),
            note: say("open", "game_step", &[]),
        }),
    })
}

fn known<'a>(setting: &'a Setting, look: &'a dyn Fn() -> BTreeMap<String, Program>) -> Known<'a> {
    Known::new(
        &setting.apps,
        if setting.installed {
            look
        } else {
            &BTreeMap::new
        },
    )
}

/// Opens it. Nothing when the expression for its windows is not one that is understood here: Python must
/// do it, and nothing was done.
pub fn open(
    asked: &Asked,
    setting: &Setting,
    look: &dyn Fn() -> BTreeMap<String, Program>,
    entries: &[PathBuf],
    desktop: &Desktop,
    going: &Going,
) -> Option<Result<Opened, Failed>> {
    if let Err(refused) = may_act(setting.caller.as_ref(), &say("open", "action", &[])) {
        return Some(Err(refused));
    }
    let place = asked.place.as_deref();
    let workspace = match sent_to(place.unwrap_or(&FACTS.default_workspace)) {
        Ok(workspace) => workspace,
        Err(refused) => return Some(Err(refused)),
    };
    let known = known(setting, look);
    let named = match known.find(&asked.app) {
        Ok(named) => named,
        Err(failed) => return Some(Err(failed)),
    };
    let windows = RegexBuilder::new(&named.program.window)
        .case_insensitive(true)
        .build()
        .ok()?;
    let opening = Opening {
        workspace,
        may_move: place.is_some() && !setting.caller.as_ref().is_some_and(Caller::is_foreign),
        named,
        windows,
        programs: Programs::new(entries),
        desktop,
        going,
    };
    Some(opening.open())
}

/// Refuses to start anything once it is too late, or nobody wants it any more. `about`: its words.
pub fn may_begin(going: &Going, about: &str) -> Result<(), Failed> {
    going.on().map_err(|over| match over {
        Over::Stopped => Failed::stopped(say(about, "stopped", &[])),
        Over::Late => Failed::new(say(about, "late", &[])),
    })
}

/// Clock ticks since the PC was started, as `/proc` counts when a process was.
fn ticks() -> u64 {
    let now = clock_gettime(ClockId::Boottime);
    let (seconds, part) = (now.tv_sec.unsigned_abs(), now.tv_nsec.unsigned_abs());
    let each = clock_ticks_per_second();
    seconds * each + part * each / 1_000_000_000
}

/// Refuses to open a window on a workspace with a fullscreen game. `in_sight`: it could land there
/// wherever it is sent, so that no other workspace helps.
pub fn spare_game(
    windows: &[Placed],
    workspace: &str,
    programs: &Programs,
    outcome: &str,
    in_sight: bool,
) -> Result<(), Failed> {
    let mut on = windows
        .iter()
        .filter(|window| window.workspace == workspace);
    let Some(game) = on.find(|window| window.is_game(programs)) else {
        return Ok(());
    };
    let class = jarvis_tools_web::text::one_line(game.class());
    let class: String = class.chars().take(FACTS.limits.app).collect();
    let app = if class.is_empty() {
        say("open", "program", &[])
    } else {
        class
    };
    let with = [
        ("app", &*app),
        ("place", &at(workspace)),
        ("outcome", outcome),
    ];
    let step = if in_sight { "in_sight" } else { "elsewhere" };
    Err(Failed::refused(say("open", "beside", &with)).outside(say("open", step, &[])))
}

/// Whether the windows belong to more than one process.
fn are_of_several<'a>(windows: impl Iterator<Item = &'a Placed>) -> bool {
    let processes: BTreeSet<_> = windows.map(|window| window.identity.3).collect();
    processes.len() > 1
}

struct Opening<'a> {
    named: Named<'a>,
    /// Finds the class of its windows.
    windows: Regex,
    workspace: &'a str,
    /// Whether it may be offered to move an open window: the user said where, and not somebody heard in
    /// what the PC plays.
    may_move: bool,
    programs: Programs<'a>,
    desktop: &'a Desktop<'a>,
    going: &'a Going<'a>,
}

impl Opening<'_> {
    fn open(&self) -> Result<Opened, Failed> {
        let unreadable = || Failed::new(say("open", "unreadable", &[]));
        let windows = self.desktop.placed().ok_or_else(unreadable)?;
        let mut open = windows.iter().filter(|window| self.is_its(window));
        if let Some(first) = open.next() {
            let is_there = first.workspace == self.workspace
                || open.any(|window| window.workspace == self.workspace);
            return Ok(self.already(&first.workspace, is_there));
        }
        let outcome = self.say("not_opened", &[]);
        spare_game(&windows, self.workspace, &self.programs, &outcome, false)?;
        self.spare_shown(&windows, &self.desktop.showing().ok_or_else(unreadable)?)?;
        let command = joined(&self.named.program.command);
        let launch = format!("[workspace {} silent] {command}", self.workspace);
        may_begin(self.going, "open")?;
        let (since, moving) = (ticks(), Until::after(MOVING));
        match self.desktop.start(&launch) {
            Start::Taken => {}
            Start::Unknown => return Err(Failed::uncertain(say("open", "unanswered", &[]))),
            Start::Not => {
                return Err(Failed {
                    note: say("open", "tell", &[]),
                    outside: self.named.outside,
                    ..Failed::new(self.say("not_taken", &[]))
                });
            }
        }
        // None of its windows was open, so each one that shows is the new program's.
        if let Some(why) = self.wait() {
            let limit = FACTS.limits.open().as_secs().to_string();
            return Ok(self.unsure(self.say(why, &[("seconds", &limit)])));
        }
        self.gather(moving);
        thread::sleep(FACTS.limits.settle());
        let Some(windows) = self.gather(moving) else {
            return Ok(self.unsure(self.say("lost", &[])));
        };
        if let Some(text) = self.astray(&windows) {
            return Ok(self.unsure(text));
        }
        let text = self.say("opened", &[]);
        Ok(Opened {
            spoken: text.clone(),
            text,
            note: if is_steam(self.named.program) {
                say("open", "steam_only", &[])
            } else {
                String::new()
            },
            ok: true,
            outside: self.named.outside,
            opened: windows.into_iter().map(|window| window.identity).collect(),
            since,
        })
    }

    fn is_its(&self, window: &Placed) -> bool {
        self.windows.is_match(window.class()).unwrap_or(false)
    }

    fn say(&self, what: &str, with: &[(&str, &str)]) -> String {
        let place = at(self.workspace);
        let about = [("name", self.named.name), ("place", &*place)];
        say("open", what, &[&about, with].concat())
    }

    /// Its window is not known to be where it belongs.
    fn unsure(&self, text: String) -> Opened {
        Opened {
            text,
            note: String::new(),
            spoken: String::new(),
            ok: false,
            outside: self.named.outside,
            opened: Vec::new(),
            since: 0,
        }
    }

    /// It is open, and a second window could not be told from the first.
    fn already(&self, workspace: &str, is_there: bool) -> Opened {
        let place = at(workspace);
        let with = [("name", self.named.name), ("place", &*place)];
        Opened {
            text: say("open", "already_open", &with),
            note: if self.may_move && !is_there {
                self.say("move", &[])
            } else {
                String::new()
            },
            spoken: say("open", "already", &with),
            ok: true,
            outside: self.named.outside,
            opened: Vec::new(),
            since: 0,
        }
    }

    /// A program can also ignore where it was sent and open where the user looks.
    fn spare_shown(&self, windows: &[Placed], showing: &BTreeSet<String>) -> Result<(), Failed> {
        let outcome = self.say("not_opened_there", &[]);
        showing
            .iter()
            .try_for_each(|shown| spare_game(windows, shown, &self.programs, &outcome, true))
    }

    /// Waits for a window of its, and gives nothing once there is one, else why the wait ended.
    fn wait(&self) -> Option<&'static str> {
        let until = Instant::now() + FACTS.limits.open();
        loop {
            let windows = self.desktop.placed().unwrap_or_default();
            if windows
                .iter()
                .any(|window| self.is_its(window) && !window.fullscreen)
            {
                return None;
            }
            if self.going.is_stopped() {
                return Some("cut_short");
            }
            if Instant::now() >= until {
                return Some("not_shown");
            }
            thread::sleep(FACTS.limits.poll());
        }
    }

    /// Where its windows are, when some are not where they belong.
    fn astray(&self, windows: &[Placed]) -> Option<String> {
        let is_astray = |window: &&Placed| window.workspace != self.workspace;
        windows.iter().find(is_astray)?;
        let is_several = are_of_several(windows.iter());
        let told = windows
            .iter()
            .filter(|window| is_several || is_astray(window));
        let places: BTreeSet<_> = told.map(|window| at(&window.workspace)).collect();
        let places = places.into_iter().collect::<Vec<_>>().join(", ");
        let what = if is_several { "several" } else { "stayed" };
        Some(self.say(what, &[("places", &places)]))
    }

    /// Moves its windows to where they belong, and gives them all as they are then, or nothing when
    /// Hyprland does not answer. One that is fullscreen stays, and so does one beside a fullscreen game
    /// or that would come beside one. All stay when they belong to several processes: the user may have
    /// opened one meanwhile. None is moved after `moving`: the PC may have slept since.
    fn gather(&self, moving: Until) -> Option<Vec<Placed>> {
        let windows = self.desktop.placed().unwrap_or_default();
        let is_held = |workspace: &str| {
            let mut on = windows
                .iter()
                .filter(|window| window.workspace == workspace);
            on.any(|window| window.is_game(&self.programs))
        };
        let target = if self.workspace == FACTS.background {
            quoted(self.workspace)
        } else {
            self.workspace.to_owned()
        };
        let its = || windows.iter().filter(|window| self.is_its(window));
        let may_move = !moving.is_over() && !are_of_several(its());
        for window in its() {
            let is_astray = window.workspace != self.workspace && !window.fullscreen;
            if may_move && is_astray && !is_held(&window.workspace) && !is_held(self.workspace) {
                let address = quoted(&format!("address:{}", window.address()));
                self.desktop.run(&format!(
                    "hl.dispatch(hl.dsp.window.move({{ workspace = {target}, follow = false, window = {address} }}))"
                ));
            }
        }
        let mut windows = self.desktop.placed()?;
        windows.retain(|window| self.is_its(window));
        Some(windows)
    }
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
mod tests {
    use std::{
        io::{Read as _, Write as _},
        os::unix::net::{UnixListener, UnixStream},
    };

    use super::*;

    /// A window that showed on workspace 3, where it was sent to 4: it is moved in time, and left where
    /// it is once the PC may have slept since the start.
    #[test]
    fn a_window_that_comes_late_is_not_moved() {
        let name = format!("jarvis-late-{}", std::process::id());
        let socket = std::env::temp_dir().join(name);
        let listener = UnixListener::bind(&socket).unwrap();
        let answers = thread::spawn(move || {
            let mut told = Vec::new();
            loop {
                let mut stream = listener.accept().unwrap().0;
                let mut asked = [0; 4096];
                let size = stream.read(&mut asked).unwrap();
                let asked = str::from_utf8(&asked[..size]).unwrap();
                let answer = match asked {
                    "" => return told,
                    "j/clients" => {
                        r#"[{"address": "0xa1", "class": "editor", "workspace": {"address": "3"}}]"#
                    }
                    _ => "ok",
                };
                if answer == "ok" {
                    told.push(asked.to_owned());
                }
                stream.write_all(answer.as_bytes()).unwrap();
            }
        });
        let editor = Program {
            command: vec!["editor".to_owned()],
            window: "^editor$".to_owned(),
        };
        let desktop = Desktop {
            socket: Some(&socket),
        };
        let going = Going::new(Until::default(), &|| false);
        let opening = Opening {
            named: Named {
                name: "editor",
                program: &editor,
                outside: false,
            },
            windows: Regex::new(&editor.window).unwrap(),
            workspace: "4",
            may_move: true,
            programs: Programs::new(&[]),
            desktop: &desktop,
            going: &going,
        };
        let late = opening.gather(Until::default()).unwrap();
        assert_eq!((late.len(), &*late[0].workspace), (1, "3"));
        opening.gather(Until::after(MOVING)).unwrap();
        UnixStream::connect(&socket).unwrap(); // the end
        let told = answers.join().unwrap();
        std::fs::remove_file(&socket).unwrap();
        assert_eq!(told.len(), 1, "{told:?}");
        assert!(told[0].contains("window.move") && told[0].contains("workspace = 4"));
    }
}
