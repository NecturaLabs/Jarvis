//! `pc_window` and `pc_window_close`: one window, changed as the user asks, and read back.
//!
//! Hyprland answers `ok` also for a window that is gone, so a change is said to be done only once the
//! window shows it. What disturbs a fullscreen game is not done, which can crash of it: the game itself
//! is only shown, taken out of fullscreen, or moved on the user's own words, and no window beside it is
//! changed.

use std::{
    thread,
    time::{Duration, Instant},
};

use jarvis_system::until::Until;
use serde::{Deserialize, Serialize};

use crate::{
    caller::{Caller, may_act, own_words},
    entries::Programs,
    facts::{FACTS, say},
    failed::Failed,
    going::Going,
    hyprland::quoted,
    open::may_begin,
    text::{folded, printable, strip},
    windows::{Desktop, Identity, Monitor, Window, at, sent_to, still},
};

/// How long after its first step a fullscreen window's move goes on: the PC may have slept since.
const CARRYING: Duration = Duration::from_secs(25);

/// How a call names its window.
#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Named {
    /// One that was listed in this request.
    Window(Identity),
    /// The one window that a program has open.
    Program(String),
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
enum Action {
    Focus,
    Move,
    FullscreenOn,
    FullscreenOff,
    FloatOn,
    FloatOff,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Asked {
    named: Named,
    action: Action,
    workspace: Option<String>,
    /// The window that this was looked at for. None while it is only looked at.
    bound: Option<Bound>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AskedClose {
    named: Named,
    bound: Option<Bound>,
}

#[derive(Deserialize)]
pub struct Setting {
    caller: Option<Caller>,
    /// The windows that somebody heard in what the PC plays has opened, all that they may change.
    #[serde(default)]
    opened: Vec<Identity>,
    /// Whether the request read text of others.
    #[serde(default = "yes")]
    outside: bool,
    /// Until when it may be begun.
    #[serde(default)]
    pub until: Until,
}

fn yes() -> bool {
    true
}

/// The window that a call is about, as the user is told of it.
#[derive(Debug, Deserialize, Serialize)]
pub struct Bound {
    address: String,
    stable: String,
    app: String,
    title: String,
}

impl Bound {
    fn new(window: &Window) -> Self {
        Self {
            address: window.address.clone(),
            stable: window.stable.clone(),
            app: window.app(),
            title: printable(&window.title, FACTS.limits.title),
        }
    }

    /// Whether the window has its address and Hyprland's own number.
    fn is(&self, now: &Self) -> bool {
        (&self.address, &self.stable) == (&now.address, &now.stable)
    }

    /// Hyprland's own number says that it is the same window, whose title may change. Without one a
    /// changed title is the only sign that another window took the address.
    fn is_titled(&self, now: &Self) -> bool {
        !now.stable.is_empty() || now.title == self.title
    }
}

/// It may be done, once Python has seen to what the request was told before.
#[derive(Debug, Serialize)]
pub struct Checked {
    window: Bound,
    /// A game would leave fullscreen, which the user must have asked for.
    leaves: bool,
    open: Vec<Identity>,
}

/// What came of it.
#[derive(Debug, Serialize)]
pub struct Changed {
    text: String,
    note: String,
    ok: bool,
    /// It did not go well, and something was changed or may have been.
    acted: bool,
    open: Vec<Identity>,
}

impl Changed {
    fn done(text: String) -> Self {
        Self {
            text,
            note: String::new(),
            ok: true,
            acted: false,
            open: Vec::new(),
        }
    }

    fn unsure(text: String, acted: bool) -> Self {
        Self {
            note: tell(),
            ok: false,
            acted,
            ..Self::done(text)
        }
    }
}

fn tell() -> String {
    say("open", "tell", &[])
}

/// Says whether the window may be changed so, before anything is.
pub fn check(
    asked: &Asked,
    setting: &Setting,
    programs: &Programs,
    desktop: &Desktop,
) -> Result<Checked, Failed> {
    let target = asked.target(setting)?;
    let looker = Looker {
        setting,
        programs,
        desktop,
    };
    let (mut checked, open) = looker.look(&asked.named, |window, seen| {
        looker.may_change(window, seen, asked.action, target, "own_words")?;
        Ok(Checked {
            window: Bound::new(window),
            leaves: asked.action == Action::FullscreenOff && window.is_game(programs),
            open: Vec::new(),
        })
    })?;
    checked.open = open;
    Ok(checked)
}

/// Changes it, after another look at all that `check` looks at.
pub fn change(
    asked: &Asked,
    setting: &Setting,
    programs: &Programs,
    desktop: &Desktop,
    going: &Going,
) -> Result<Changed, Failed> {
    let target = asked.target(setting)?;
    let looker = Looker {
        setting,
        programs,
        desktop,
    };
    let (mut changed, open) = looker.look(&asked.named, |window, seen| {
        let now = Bound::new(window);
        let is_bound = |bound: &Bound| bound.is(&now) && bound.is_titled(&now);
        if !asked.bound.as_ref().is_some_and(is_bound) {
            return Err(Failed::new(say("window", "other", &[])));
        }
        looker.may_change(window, seen, asked.action, target, "became_fullscreen")?;
        looker.change(window, asked.action, target, going)
    })?;
    changed.open = open;
    Ok(changed)
}

/// Says whether the window may be closed, before it is.
pub fn check_close(
    asked: &AskedClose,
    setting: &Setting,
    programs: &Programs,
    desktop: &Desktop,
) -> Result<Checked, Failed> {
    let looker = Looker {
        setting,
        programs,
        desktop,
    };
    let (mut checked, open) = looker.closing(&asked.named, |window| {
        Ok(Checked {
            window: Bound::new(window),
            leaves: false,
            open: Vec::new(),
        })
    })?;
    checked.open = open;
    Ok(checked)
}

/// Asks the window to close, as its close button does, and says whether it went.
pub fn close(
    asked: &AskedClose,
    setting: &Setting,
    programs: &Programs,
    desktop: &Desktop,
    going: &Going,
) -> Result<Changed, Failed> {
    let looker = Looker {
        setting,
        programs,
        desktop,
    };
    let (mut changed, open) = looker.closing(&asked.named, |window| {
        let now = Bound::new(window);
        let Some(bound) = asked.bound.as_ref().filter(|bound| bound.is(&now)) else {
            return Err(Failed::new(say("close", "other", &[])));
        };
        if !bound.is_titled(&now) {
            return Err(Failed::new(say("close", "title_changed", &[])));
        }
        let app = [("app", &*bound.app)];
        may_begin(going, "close")?;
        let window = quoted(&format!("address:{}", bound.address));
        if !desktop.run(&format!(
            "hl.dispatch(hl.dsp.window.close({{ window = {window} }}))"
        )) {
            return Err(Failed::new(say("close", "not_taken", &app)).outside(""));
        }
        let limit = FACTS.limits.close();
        let is_gone = |windows: &[Window]| at_address(windows, &bound.address).is_none();
        if looker.once(limit, is_gone).is_some() {
            return Ok(Changed::done(say("close", "closed", &app)));
        }
        let seconds = limit.as_secs().to_string();
        let with = [app[0], ("seconds", &*seconds)];
        Ok(Changed::unsure(say("close", "still_open", &with), true))
    })?;
    changed.open = open;
    Ok(changed)
}

impl Asked {
    /// Where a window is moved to, or nothing for what is done where it is. Refuses first who may not ask.
    fn target(&self, setting: &Setting) -> Result<Option<&str>, Failed> {
        may_act(setting.caller.as_ref(), &say("window", "action", &[]))?;
        if self.action != Action::Move {
            return Ok(None);
        }
        let Some(workspace) = &self.workspace else {
            return Err(Failed::new(say("window", "which_workspace", &[])));
        };
        sent_to(workspace).map(Some)
    }
}

impl Named {
    /// The window among those that are open now.
    fn find(&self, windows: &[Window]) -> Result<Window, Failed> {
        let program = match self {
            Self::Window(listed) => return still(listed, windows.to_vec()),
            Self::Program(program) => program,
        };
        let wanted = folded(strip(program));
        let mut found = windows.iter().filter(|window| {
            let app = folded(&window.app());
            app == wanted || app.rsplit('.').next() == Some(&wanted)
        });
        let first = found.next();
        let more = found.count();
        if let (Some(window), 0) = (first, more) {
            return Ok(window.clone());
        }
        let what = if first.is_none() { "none" } else { "several" };
        let name = printable(program, FACTS.limits.title);
        let with = [("name", &*name), ("count", &(more + 1).to_string())];
        Err(Failed::new(say("window", what, &with)))
    }
}

impl Action {
    fn is_done(self, window: &Window, target: Option<&str>) -> bool {
        match self {
            Self::Focus => window.focused,
            Self::Move => Some(&*window.workspace) == target,
            Self::FullscreenOn => window.fullscreen,
            Self::FullscreenOff => !window.fullscreen,
            Self::FloatOn => window.floating,
            Self::FloatOff => !window.floating,
        }
    }

    /// Its name in the contract.
    fn name(self) -> &'static str {
        match self {
            Self::Focus => "focus",
            Self::Move => "move",
            Self::FullscreenOn => "fullscreen_on",
            Self::FullscreenOff => "fullscreen_off",
            Self::FloatOn => "float_on",
            Self::FloatOff => "float_off",
        }
    }

    /// What Hyprland is told. `target`: from `sent_to`, so that it can be put in as it is.
    fn lua(self, address: &str, target: Option<&str>) -> String {
        let window = quoted(&format!("address:{address}"));
        let done = match self {
            Self::Focus => format!("focus({{ window = {window} }})"),
            Self::Move => {
                let target = target.unwrap_or_default();
                let place = if target == FACTS.background {
                    quoted(target)
                } else {
                    target.to_owned()
                };
                format!("window.move({{ workspace = {place}, follow = false, window = {window} }})")
            }
            Self::FullscreenOn | Self::FullscreenOff => {
                let how = if self == Self::FullscreenOn {
                    "set"
                } else {
                    "unset"
                };
                format!(
                    r#"window.fullscreen({{ mode = "fullscreen", action = "{how}", window = {window} }})"#
                )
            }
            Self::FloatOn | Self::FloatOff => {
                let how = if self == Self::FloatOn { "on" } else { "off" };
                format!(r#"window.float({{ action = "{how}", window = {window} }})"#)
            }
        };
        format!("hl.dispatch(hl.dsp.{done})")
    }
}

/// Refuses what could disturb a game, in the words of a program and a step of Jarvis's.
fn spared(about: &str, what: &str, with: &[(&str, &str)]) -> Failed {
    Failed::refused(say(about, what, with)).outside(tell())
}

/// Every window as it was last, and the monitors as they were just before, or why they are not known.
struct Seen {
    windows: Vec<Window>,
    monitors: Result<Vec<Monitor>, Failed>,
}

struct Looker<'a> {
    setting: &'a Setting,
    programs: &'a Programs<'a>,
    desktop: &'a Desktop<'a>,
}

impl Looker<'_> {
    /// Looks at the windows last, so that they are as fresh as can be when something is done to one.
    fn see(&self) -> Result<Seen, Failed> {
        self.programs.read();
        let monitors = self.desktop.monitors();
        let windows = self.desktop.windows()?;
        Ok(Seen { windows, monitors })
    }

    /// Finds the window that a call names, and gives with what came of `then` every window that was open.
    fn look<T>(
        &self,
        named: &Named,
        then: impl FnOnce(&Window, &Seen) -> Result<T, Failed>,
    ) -> Result<(T, Vec<Identity>), Failed> {
        let seen = self.see()?;
        let open: Vec<_> = seen.windows.iter().map(Window::identity).collect();
        let found = named.find(&seen.windows);
        match found.and_then(|window| then(&window, &seen)) {
            Ok(done) => Ok((done, open)),
            Err(failed) => Err(Failed {
                open: Some(open),
                ..failed
            }),
        }
    }

    /// The same for a window that is to be closed, when it may be.
    fn closing<T>(
        &self,
        named: &Named,
        then: impl FnOnce(&Window) -> Result<T, Failed>,
    ) -> Result<(T, Vec<Identity>), Failed> {
        let action = say("close", "action", &[]);
        may_act(self.setting.caller.as_ref(), &action)?;
        if self.setting.outside {
            return Err(Failed::refused(say(
                "owner",
                "only",
                &[("action", &action)],
            )));
        }
        self.look(named, |window, seen| {
            self.is_theirs(window, "close")?;
            if window.is_game(self.programs) {
                return Err(spared("close", "spared", &[("app", &window.app())]));
            }
            self.spare_beside(window, &seen.windows)?;
            then(window)
        })
    }

    /// Somebody heard in what the PC plays changes only what they opened.
    fn is_theirs(&self, window: &Window, verb: &str) -> Result<(), Failed> {
        let caller = self.setting.caller.as_ref();
        if caller.is_none_or(Caller::is_foreign)
            && !self.setting.opened.contains(&window.identity())
        {
            return Err(Failed::refused(say("window", "callers", &[("verb", verb)])));
        }
        Ok(())
    }

    fn game_on<'a>(
        &self,
        workspace: &str,
        windows: &'a [Window],
        but: &Window,
    ) -> Option<&'a Window> {
        windows.iter().find(|window| {
            window.workspace == workspace
                && window.address != but.address
                && window.is_game(self.programs)
        })
    }

    fn spare_beside(&self, window: &Window, windows: &[Window]) -> Result<(), Failed> {
        match self.game_on(&window.workspace, windows, window) {
            Some(game) => {
                let with = [("app", &*window.app()), ("beside", &*game.app())];
                Err(spared("window", "beside", &with))
            }
            None => Ok(()),
        }
    }

    /// `moved`: what is said when a game would be moved, and not on the user's own words.
    fn may_change(
        &self,
        window: &Window,
        seen: &Seen,
        action: Action,
        target: Option<&str>,
        moved: &str,
    ) -> Result<(), Failed> {
        let windows = &seen.windows;
        self.is_theirs(window, "change")?;
        let app = window.app();
        if window.is_game(self.programs) {
            match action {
                Action::Focus | Action::FullscreenOff => {}
                Action::Move if own_words(self.setting.caller.as_ref()) => {}
                Action::Move => return Err(spared("window", moved, &[("app", &app)])),
                _ => return Err(spared("window", "spared", &[("app", &app)])),
            }
        }
        self.spare_beside(window, windows)?;
        if let Some(target) = target
            && let Some(game) = self.game_on(target, windows, window)
        {
            let place = at(target);
            let with = [("place", &*capital(&place)), ("app", &*game.app())];
            return Err(spared("window", "joins", &with));
        }
        if let Some(game) = self.covered(window, seen, action, target)? {
            let with = [("app", &*app), ("covered", &*game.app())];
            return Err(spared("window", "covers", &with));
        }
        Ok(())
    }

    /// The game that the window would be laid over, as special workspaces are. Showing a window opens
    /// its special workspace over a monitor. The others lay it over a game only where that workspace is on
    /// screen already.
    fn covered<'a>(
        &self,
        window: &Window,
        seen: &'a Seen,
        action: Action,
        target: Option<&str>,
    ) -> Result<Option<&'a Window>, Failed> {
        let laid = target.unwrap_or(&window.workspace);
        let covers = match action {
            Action::Focus => true,
            Action::Move | Action::FullscreenOn | Action::FloatOn => {
                !action.is_done(window, target)
            }
            Action::FullscreenOff | Action::FloatOff => false,
        };
        if !covers || !laid.starts_with("special:") {
            return Ok(None);
        }
        let monitors = seen.monitors.as_ref().map_err(Clone::clone)?;
        let is_below = |workspace: &str| {
            let mut over = monitors
                .iter()
                .filter(|monitor| action == Action::Focus || monitor.is_covered_by(laid));
            over.any(|monitor| monitor.has(workspace))
        };
        Ok(seen
            .windows
            .iter()
            .find(|window| is_below(&window.workspace) && window.is_game(self.programs)))
    }

    fn change(
        &self,
        window: &Window,
        action: Action,
        target: Option<&str>,
        going: &Going,
    ) -> Result<Changed, Failed> {
        let (app, place) = (window.app(), target.map(at).unwrap_or_default());
        let with = [("app", &*app), ("place", &*place)];
        let of = |what: &str| say("window", &format!("{}_{what}", action.name()), &with);
        if action.is_done(window, target) {
            let with = [with[0], ("state", &*of("state"))];
            return Ok(Changed::done(say("window", "already", &with)));
        }
        may_begin(going, "window")?;
        if window.fullscreen && action == Action::Move {
            return Ok(self.carry(window, target, &with, Until::after(CARRYING)));
        }
        if !self.desktop.run(&action.lua(&window.address, target)) {
            return Err(Failed::new(say("window", "not_taken", &with)).outside(""));
        }
        if let Some((Some(_), _)) = self.seen(window, action, target) {
            return Ok(Changed::done(of("done")));
        }
        let with = [("what", &*of("asked"))];
        Ok(Changed::unsure(say("window", "unseen", &with), true))
    }

    /// Moves a fullscreen window: out of fullscreen, to its place, and fullscreen again there. Each step
    /// is seen before the next, and one that is not ends it. So does a window that closed, whose address
    /// another may have by then (and what the step was told may have changed that one), and a game that became fullscreen meanwhile where the window is or goes.
    /// A request that ended does not: a window left half-way is worse (ADR 0080). None is begun after
    /// `carrying`.
    fn carry(
        &self,
        window: &Window,
        target: Option<&str>,
        with: &[(&str, &str)],
        carrying: Until,
    ) -> Changed {
        let mut before: Option<(Window, Seen)> = None;
        for (action, stays, stopped) in [
            (Action::FullscreenOff, "stays", ""),
            (Action::Move, "stays_small", "stopped_small"),
            (
                Action::FullscreenOn,
                "stays_small_there",
                "stopped_small_there",
            ),
        ] {
            let target = target.filter(|_| action == Action::Move);
            // `change` looked at all this before the first step.
            if let Some((now, seen)) = &before {
                if action.is_done(now, target) {
                    continue;
                }
                let may = self.may_change(now, seen, action, target, "became_fullscreen");
                if let Err(failed) = may {
                    let with = [with, &[("why", &*failed.text)]].concat();
                    return Changed::unsure(say("window", stopped, &with), true);
                }
            }
            let is_told =
                !carrying.is_over() && self.desktop.run(&action.lua(&window.address, target));
            let seen = is_told.then(|| self.seen(window, action, target)).flatten();
            let Some((now, seen)) = seen else {
                // Hyprland may still do what it was told.
                let is_first = action == Action::FullscreenOff;
                let stays = if is_first && is_told {
                    "stays_unseen"
                } else {
                    stays
                };
                return Changed::unsure(say("window", stays, with), is_told || !is_first);
            };
            let Some(now) = now else {
                return Changed::unsure(say("window", "closed_moving", with), true);
            };
            before = Some((now, seen));
        }
        Changed::done(say("window", "carried", with))
    }

    /// The window once it shows what was done, with all that was seen then. Nothing in its place when another
    /// has its address by now: it closed.
    fn seen(
        &self,
        window: &Window,
        action: Action,
        target: Option<&str>,
    ) -> Option<(Option<Window>, Seen)> {
        let is_it = |now: &&Window| now.identity() == window.identity();
        let is_over = |windows: &[Window]| {
            at_address(windows, &window.address)
                .is_some_and(|now| !is_it(&now) || action.is_done(now, target))
        };
        let seen = self.once(FACTS.limits.verify(), is_over)?;
        let now = at_address(&seen.windows, &window.address).filter(is_it);
        Some((now.cloned(), seen))
    }

    /// Reads the windows until they are as they should be, and gives them, or nothing when that took too
    /// long. A list that Hyprland does not give says nothing.
    fn once(&self, wait: Duration, is_so: impl Fn(&[Window]) -> bool) -> Option<Seen> {
        let until = Instant::now() + wait;
        loop {
            if let Ok(seen) = self.see()
                && is_so(&seen.windows)
            {
                return Some(seen);
            }
            if Instant::now() >= until {
                return None;
            }
            thread::sleep(FACTS.limits.look());
        }
    }
}

fn at_address<'a>(windows: &'a [Window], address: &str) -> Option<&'a Window> {
    windows.iter().find(|window| window.address == address)
}

/// With a capital first letter.
fn capital(text: &str) -> String {
    let mut chars = text.chars();
    let first = chars.next().map(|c| c.to_ascii_uppercase());
    first.into_iter().chain(chars).collect()
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
mod tests {
    use std::os::unix::net::UnixListener;

    use super::*;

    /// The PC may have slept since the first step, and the user may have done something else since.
    #[test]
    fn a_fullscreen_window_is_not_moved_on_after_its_time() {
        let name = format!("jarvis-carry-{}", std::process::id());
        let socket = std::env::temp_dir().join(name);
        let hyprland = UnixListener::bind(&socket).unwrap();
        hyprland.set_nonblocking(true).unwrap();
        let window = serde_json::json!({"address": "0xa1", "mapped": true, "fullscreen": 2, "workspace": {"address": "1"}});
        let window = Window::read(window.as_object().unwrap()).unwrap();
        let setting = serde_json::from_str(r#"{"caller": null}"#).unwrap();
        let looker = Looker {
            setting: &setting,
            programs: &Programs::new(&[]),
            desktop: &Desktop {
                socket: Some(&socket),
            },
        };
        let said = looker.carry(&window, Some("3"), &[], Until::default());
        let asked = hyprland.accept();
        std::fs::remove_file(&socket).unwrap();
        assert!(asked.is_err());
        assert!(!said.ok && !said.acted, "{said:?}");
    }
}
