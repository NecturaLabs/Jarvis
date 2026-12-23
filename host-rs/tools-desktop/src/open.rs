//! `open_app`: one program, on the workspace that the user chose, and no other.
//!
//! Hyprland starts it, so that it opens there without taking the focus. Then the windows are read until
//! one of the program's shows, it is moved if it landed elsewhere, and it is said where it is only once
//! it was seen there. A window that was open before is never moved, and nothing opens beside a
//! fullscreen game, which can crash of it.

use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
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
        started_by: if setting.caller.as_ref().is_some_and(Caller::is_foreign) {
            StartedBy::Heard(new_mark())
        } else {
            StartedBy::User
        },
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

/// A name that no other start has, or nothing when the system gives none.
fn new_mark() -> Option<String> {
    let mark = fs::read_to_string("/proc/sys/kernel/random/uuid").ok()?;
    Some(mark.trim().to_owned()).filter(|mark| !mark.is_empty())
}

/// Whether the process was started with this in its environment. Not known counts as no.
fn carries(pid: i64, mark: &str) -> bool {
    let environment = fs::read(format!("/proc/{pid}/environ")).unwrap_or_default();
    let mark = format!("{}={mark}", FACTS.mark);
    environment
        .split(|byte| *byte == 0)
        .any(|entry| entry == mark.as_bytes())
}

/// Who has the program started.
enum StartedBy {
    User,
    /// Somebody heard in what the PC plays, with the mark that all has which is started for them.
    Heard(Option<String>),
}

impl StartedBy {
    /// Whether the process counts as of what was started. For somebody heard it must be known.
    fn may_have_begun(&self, pid: i64) -> bool {
        match self {
            Self::User => true,
            Self::Heard(None) => false,
            Self::Heard(Some(mark)) => carries(pid, mark),
        }
    }
}

struct Opening<'a> {
    named: Named<'a>,
    /// Finds the class of its windows.
    windows: Regex,
    workspace: &'a str,
    /// Whether it may be offered to move an open window: the user said where, and not somebody heard in
    /// what the PC plays.
    may_move: bool,
    started_by: StartedBy,
    programs: Programs<'a>,
    desktop: &'a Desktop<'a>,
    going: &'a Going<'a>,
}

impl Opening<'_> {
    fn open(&self) -> Result<Opened, Failed> {
        let unreadable = || Failed::new(say("open", "unreadable", &[]));
        // The windows last, so that they are as fresh as can be when it is started.
        self.programs.read();
        let showing = self.desktop.showing();
        let windows = self.desktop.placed().ok_or_else(unreadable)?;
        let mut open = windows.iter().filter(|window| self.is_its(window));
        if let Some(first) = open.next() {
            let is_there = first.workspace == self.workspace
                || open.any(|window| window.workspace == self.workspace);
            return Ok(self.already(&first.workspace, is_there));
        }
        let outcome = self.say("not_opened", &[]);
        spare_game(&windows, self.workspace, &self.programs, &outcome, false)?;
        self.spare_shown(&windows, &showing.ok_or_else(unreadable)?)?;
        let mut command = joined(&self.named.program.command);
        // The user may open the same program just now: what is started for others is known by its mark.
        if let StartedBy::Heard(Some(mark)) = &self.started_by {
            command = format!("{}={mark} {command}", FACTS.mark);
        }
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
        // None of its windows was open, so one that shows is the new program's or the user's own.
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
            opened: self
                .its_own(windows.iter())
                .map(|window| window.identity.clone())
                .into_iter()
                .collect(),
            since,
        })
    }

    fn is_its(&self, window: &Placed) -> bool {
        self.windows.is_match(window.class()).unwrap_or(false)
    }

    /// The window of what was started here, when it is known: the only one that shows. Of several, one
    /// may be the user's own. When it was started for somebody heard, one alone may be too, unless it
    /// has the mark.
    fn its_own<'w>(&self, mut windows: impl Iterator<Item = &'w Placed>) -> Option<&'w Placed> {
        let window = windows.next()?;
        if windows.next().is_some() {
            return None;
        }
        Some(window).filter(|window| self.started_by.may_have_begun(window.identity.3))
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

    /// Where its windows are, when some are not where they belong. `windows`: only its own.
    fn astray(&self, windows: &[Placed]) -> Option<String> {
        let is_astray = |window: &Placed| window.workspace != self.workspace;
        if !windows.iter().any(is_astray) {
            return None;
        }
        let places: BTreeSet<_> = windows.iter().map(|window| at(&window.workspace)).collect();
        let places = places.into_iter().collect::<Vec<_>>().join(", ");
        let what = if self.its_own(windows.iter()).is_some() {
            "stayed"
        } else {
            "several"
        };
        Some(self.say(what, &[("places", &places)]))
    }

    /// Moves its window to where it belongs, and gives all of its windows as they are then, or nothing
    /// when Hyprland does not answer. Only the one window that shows is moved, and only one that is known
    /// to be of what was started: of several, one may be the user's own. One that is fullscreen stays,
    /// and so does one beside a fullscreen game or that would come beside one. None is moved after
    /// `moving`: the PC may have slept since.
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
        let its = windows.iter().filter(|window| self.is_its(window));
        if let Some(window) = self.its_own(its) {
            let is_astray = window.workspace != self.workspace && !window.fullscreen;
            let may_move = is_astray && !moving.is_over();
            if may_move && !is_held(&window.workspace) && !is_held(self.workspace) {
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

    #[test]
    fn what_was_started_is_known_by_the_mark_of_that_start() {
        let (mark, other) = (new_mark().unwrap(), new_mark().unwrap());
        assert_ne!(mark, other);
        let mut sleep = std::process::Command::new("/usr/bin/sleep");
        let mut begun = sleep.arg("60").env(&FACTS.mark, &mark).spawn().unwrap();
        let pid = i64::from(begun.id());
        // For a moment after the start a process has no environment yet.
        let until = Until::after(Duration::from_secs(10));
        while !carries(pid, &mark) && !until.is_over() {
            thread::sleep(Duration::from_millis(1));
        }
        let found = [&*mark, &other, &mark[..8], ""].map(|mark| carries(pid, mark));
        begun.kill().unwrap();
        begun.wait().unwrap();
        assert_eq!(found, [true, false, false, false]);
        assert!(!carries(0, &mark) && !carries(-1, &mark));
        let own = i64::from(std::process::id());
        assert!(StartedBy::User.may_have_begun(own));
        assert!(!StartedBy::Heard(None).may_have_begun(own));
        assert!(!StartedBy::Heard(Some(mark)).may_have_begun(own));
    }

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
            started_by: StartedBy::User,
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
