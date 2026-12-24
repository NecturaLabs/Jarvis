//! The switch between the normal mode and coding mode (ADR 0017): the model server's files, the server
//! itself, and the mode that every process of Jarvis reads.
//!
//! One server runs with one profile, so one model is in memory at a time. A switch leaves all of it on
//! one mode, the new one or the old:
//!
//! - It is noted in `mode.json` before the first file changes. A switch that is killed leaves that note,
//!   and the next one restarts the server on the files of one mode.
//! - The new mode is saved as soon as the server answers on the new files. The load of the model, which
//!   takes minutes, comes after that.
//! - When the server does not come back, its old files are, and it is restarted on them.
//!
//! It never starts a server that is off. Then only the files and the mode change, and the server loads
//! the other model when somebody starts it next.

use std::{
    fs, io, thread,
    time::{Duration, Instant, SystemTime},
};

use serde_json::{Map, Value, json};

use crate::{
    Refused,
    contract::said,
    lifecycle::Talk,
    loading::Bar,
    memory,
    mode::{self, By, Saved},
    place::Place,
    profile::{strata_profile, write_strata_profile},
    python::trouble,
    runconfig::{model_name, model_title},
    server::Server,
    strata::{Mode, Role, Strata},
    systemd::{Down, Systemd},
    units::{self, STRATA},
};

/// How often a restarted server is asked whether it answers.
const AGAIN: Duration = Duration::from_millis(500);
/// Only a thinking call without a limit of its own uses it, and Jarvis's have one. So a change of it
/// alone restarts nothing.
const NO_RESTART: &str = "reasoning_budget_tokens";

/// Who asks for a switch, and what they show of it.
pub trait Asker: Talk {
    /// Whether the voice service is in a request, which a switch would cut off. A request that holds the
    /// lock for it is seen without this.
    fn busy(&mut self) -> bool;

    /// Whether the switch is not wanted any more. Before anything changed it is then not made, and
    /// after that nobody waits for the model.
    fn stopped(&self) -> bool;

    /// Requests may begin again, and no other switch can yet: a request that asked for this one takes its
    /// mark back.
    fn freed(&mut self) {}

    /// What shows the load on a terminal, until it is dropped.
    fn loading(&mut self, _to: Mode) -> Option<Bar> {
        None
    }

    /// Writes an event to the audit log.
    fn audit(&mut self, event: &str, about: Map<String, Value>);
}

/// How a switch ended.
#[derive(Clone, Debug, PartialEq)]
pub struct Switched {
    /// The mode Jarvis is in now.
    pub mode: Mode,
    /// Whether it was in the other one, or not all of it was in this one.
    pub changed: bool,
    pub restarted: bool,
    pub seconds: f64,
    /// How far the model is that was asked for.
    pub load: Load,
    /// Whether nothing was done, as nobody wanted it any more.
    pub stopped: bool,
    /// Why it was not made.
    pub error: Option<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Load {
    /// Nobody asked for it: the server was not restarted, or had no model in memory before.
    None,
    Done,
    /// It goes on in the server.
    GoesOn,
    /// The server is off, and loads it when it is started.
    Off,
}

impl Switched {
    fn to(mode: Mode) -> Self {
        Self {
            mode,
            changed: false,
            restarted: false,
            seconds: 0.0,
            load: Load::None,
            stopped: false,
            error: None,
        }
    }

    fn refused(mode: Mode, why: String) -> Self {
        Self {
            error: Some(why),
            ..Self::to(mode)
        }
    }

    /// What the user is told. Nothing for a switch that was stopped.
    pub fn line(&self, values: &Map<String, Value>) -> String {
        if let Some(why) = &self.error {
            return why.clone();
        }
        if self.stopped {
            return String::new();
        }
        let strata = Strata::of(values, self.mode);
        let mode = ("mode", self.mode.name().to_owned());
        if strata.mode == Role::Remote {
            let name = if self.changed {
                "switch_now_remote"
            } else {
                "switch_same_remote"
            };
            return said(name, &[mode]);
        }
        let name = ("name", model_name(&strata));
        if !self.changed {
            return said("switch_same", &[mode, name]);
        }
        let took = match self.load {
            Load::Done => {
                let seconds = format!("{:.0}", self.seconds.round_ties_even());
                said("switch_loaded", &[("seconds", seconds)])
            }
            Load::GoesOn => said("switch_loading", &[]),
            _ if self.restarted => said("switch_restarted", &[]),
            _ => String::new(),
        };
        let now = said("switch_now", &[mode, name, ("took", took)]);
        match self.load {
            Load::Off => format!("{now} {}", said("switch_off", &[])),
            _ => now,
        }
    }
}

/// The model server's profile and unit as they are on the disk.
type Texts = [Option<String>; 2];

/// What came of the restart.
enum Came {
    Back(Load),
    /// Somebody turned the server off meanwhile, and it stays off.
    Off,
    /// It did not come back.
    Not,
}

/// Seconds since 1970.
fn now() -> f64 {
    let since = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH);
    since.unwrap_or_default().as_secs_f64()
}

/// Changes the mode for one who asks.
pub struct Switcher<'a> {
    place: &'a Place,
    values: &'a Map<String, Value>,
    systemd: Systemd<'a>,
    asker: &'a mut dyn Asker,
}

/// The mode that is wished for.
#[derive(Clone, Copy)]
enum Wish {
    To(Mode, By),
    /// The normal one, when coding mode has gone unused too long.
    Back,
    /// The one that is saved, when a switch to another was killed.
    Whole,
}

impl<'a> Switcher<'a> {
    /// `values` are the settings of the Jarvis that switches.
    pub fn new(place: &'a Place, values: &'a Map<String, Value>, asker: &'a mut dyn Asker) -> Self {
        let systemd = Systemd { place };
        Self {
            place,
            values,
            systemd,
            asker,
        }
    }

    /// Puts Jarvis in a mode. Nothing changes when it is in it with all its files, when a request is
    /// being answered, when the mode's model cannot be served, or when it does not fit into memory. A
    /// second switch waits for the first.
    ///
    /// # Errors
    ///
    /// The mode or a lock's file cannot be written.
    pub fn switch(&mut self, to: Mode, by: By) -> io::Result<Switched> {
        self.wished(Wish::To(to, by))
    }

    /// Goes back to the normal mode when coding mode has gone unused for `coding.back_after_s`.
    ///
    /// # Errors
    ///
    /// As for `switch`.
    pub fn back_when_idle(&mut self) -> io::Result<Switched> {
        self.wished(Wish::Back)
    }

    /// Makes a switch that was killed whole, in the mode that is saved. One that is under way holds the
    /// lock this waits for, and has ended then.
    ///
    /// # Errors
    ///
    /// As for `switch`.
    pub fn mend(&mut self) -> io::Result<Switched> {
        self.wished(Wish::Whole)
    }

    fn wished(&mut self, wish: Wish) -> io::Result<Switched> {
        let refused = |why| {
            let mode = Saved::read(self.place).mode;
            Ok(Switched::refused(mode, said(why, &[])))
        };
        let served = mode::MODES.map(|mode| self.strata(mode));
        if served.iter().any(|strata| strata.mode == Role::Backend) {
            return refused("switch_backend");
        }
        let known = |strata: &Strata| {
            strata.mode != Role::Local || Server::of(self.values, strata, self.place).is_some()
        };
        if !served.iter().all(known) {
            return refused("switch_no_server");
        }
        let asker = &*self.asker;
        let Some(_no_other) = mode::lock_unless(self.place, &|| asker.stopped())? else {
            return Ok(self.not_wanted());
        };
        let done = self.alone(wish);
        self.asker.freed();
        done
    }

    fn not_wanted(&self) -> Switched {
        Switched {
            stopped: true,
            ..Switched::to(mode::current(self.place))
        }
    }

    fn strata(&self, mode: Mode) -> Strata {
        Strata::of(self.values, mode)
    }

    /// With the lock of the mode held.
    fn alone(&mut self, wish: Wish) -> io::Result<Switched> {
        let state = Saved::read(self.place);
        let (to, by) = match wish {
            Wish::To(to, by) => (to, by),
            Wish::Back => (Mode::Normal, By::Idle),
            Wish::Whole => (state.mode, state.by),
        };
        if state.mode == to && !self.out_of_step(&state) {
            return Ok(Switched::to(to));
        }
        // Requests are held off first, then asked about: none begins between the two.
        let nobody = mode::nobody_answering(self.place)?;
        if nobody.is_none() || self.asker.busy() {
            return Ok(Switched::refused(state.mode, said("switch_answering", &[])));
        }
        // A request that ended meanwhile has noted that it used the mode.
        let unwanted = match wish {
            Wish::To(..) => false,
            Wish::Back => !self.unused_too_long(),
            Wish::Whole => state.pending.is_none(),
        };
        if unwanted || self.asker.stopped() {
            return Ok(self.not_wanted());
        }
        self.make(to, by, &state)
    }

    /// Whether coding mode has gone unused for too long. Never when no time is set.
    fn unused_too_long(&self) -> bool {
        let state = Saved::read(self.place);
        let after = self
            .values
            .get("coding")
            .and_then(|coding| coding["back_after_s"].as_f64());
        let after = after.unwrap_or_default();
        state.mode == Mode::Coding && after > 0.0 && now() - state.used > after
    }

    /// Whether the server may run another mode than the one that is saved: a switch was killed.
    fn out_of_step(&self, state: &Saved) -> bool {
        let strata = self.strata(state.mode);
        if strata.mode != Role::Local {
            return false;
        }
        let [profile, _] = self.texts();
        let differs = || match strata_profile(&strata, self.place) {
            Ok(wanted) => profile_changed(&wanted, profile.as_deref()),
            Err(_) => true, // the switch says what is wrong with it
        };
        state.pending.is_some() || (profile.is_some() && differs())
    }

    /// With requests held off, too.
    fn make(&mut self, to: Mode, by: By, state: &Saved) -> io::Result<Switched> {
        let began = Instant::now();
        let served = self.strata(to);
        if served.mode == Role::Remote {
            self.tell(to, &served, false);
            self.save(to, by, state.load_s.clone())?;
            return Ok(self.made(to, by, state, began, Switched::to(to)));
        }
        let before = self.texts();
        let restarts = match self.begin(to, state, &before) {
            Ok(Begun::Written(restarts)) => restarts,
            Ok(Begun::Not(why)) => return Ok(Switched::refused(state.mode, why)),
            Err(why) => {
                // The server was not restarted: with its files back it runs what it ran before.
                if self.write(state.mode).is_ok() {
                    let _ = state.write(self.place); // a note that a killed switch left stays
                }
                let about = [("to", to.name().to_owned()), ("why", why.0)];
                return Ok(Switched::refused(
                    state.mode,
                    said("switch_unserved", &about),
                ));
            }
        };
        let mut done = Switched::to(to);
        // One that says nothing of itself is asked to restart all the same, which starts no server that
        // is off.
        let off = |state: &str| matches!(state, "inactive" | "failed" | "deactivating");
        if !restarts {
            self.tell(to, &served, false);
        } else if off(&self.systemd.state(STRATA)) {
            done.load = Load::Off;
        } else {
            self.tell(to, &served, true);
            let was_loaded = self.now(state.mode).as_deref() == Some("loaded");
            let bar = self.asker.loading(to);
            let came = self.restart(to, by, state, was_loaded);
            let back = matches!(came, Came::Not).then(|| self.put_back(to, state, was_loaded));
            drop(bar);
            match came {
                Came::Back(load) => (done.restarted, done.load) = (true, load),
                Came::Off => done.load = Load::Off,
                Came::Not => {
                    let why = self.failed(to, state.mode, back == Some(true));
                    let refused = Switched::refused(state.mode, why);
                    return Ok(Switched {
                        restarted: true,
                        ..refused
                    });
                }
            }
        }
        if !done.restarted
            && let Err(why) = self.save(to, by, state.load_s.clone())
        {
            // The server runs what it ran before, or is off: its files and the mode are the old ones.
            let _ = self.write(state.mode);
            return Err(why);
        }
        Ok(self.made(to, by, state, began, done))
    }

    /// Writes the server's files for a mode, unless its model cannot or must not be loaded, and returns
    /// whether the server has to be restarted for them.
    fn begin(&mut self, to: Mode, state: &Saved, before: &Texts) -> Result<Begun, Refused> {
        let served = self.strata(to);
        let half = state.pending.is_some();
        let changes = self.changes(&served, before)?;
        let has_unit = before[1].is_some();
        if has_unit && (half || changes) {
            let mode = || state.mode.name().to_owned();
            match &*self.systemd.state(STRATA) {
                "unknown" => {
                    return Ok(Begun::Not(said("switch_unknown", &[("mode", mode())])));
                }
                "active" | "activating" | "reloading" => {
                    let verdict = memory::check(&served, self.place);
                    if verdict.short() {
                        // Before a file is written: none is newer than the server then, and nothing
                        // reloads its model for no reason later.
                        self.asker
                            .audit("ram_refused", verdict.event("mode switch"));
                        let to = ("to", to.name().to_owned());
                        let about = [to, ("mode", mode()), ("why", verdict.why())];
                        return Ok(Begun::Not(said("switch_no_room", &about)));
                    }
                }
                _ => {}
            }
        }
        self.note(to, state)?;
        // After a killed switch the server may run the files of either mode.
        Ok(Begun::Written(self.write(to)? || (half && has_unit)))
    }

    /// Notes that a switch is being made. The mode that is saved stays the old one.
    fn note(&self, to: Mode, state: &Saved) -> Result<(), Refused> {
        let note = Saved {
            pending: Some(to),
            ..state.clone()
        };
        let path = format!("{}/mode.json", self.place.state);
        let written = note.write(self.place);
        written.map_err(|why| Refused(trouble(&why, &path)))
    }

    /// Saves the new mode.
    fn save(&self, to: Mode, by: By, load_s: Map<String, Value>) -> io::Result<()> {
        let state = Saved {
            mode: to,
            by,
            used: now(),
            load_s,
            pending: None,
        };
        state.write(self.place)
    }

    /// Notes a switch that was made, and how long the load took if it was seen to end.
    fn made(
        &mut self,
        to: Mode,
        by: By,
        state: &Saved,
        began: Instant,
        done: Switched,
    ) -> Switched {
        let seconds = (began.elapsed().as_secs_f64() * 10.0).round_ties_even() / 10.0;
        if done.load == Load::Done {
            let mut load_s = state.load_s.clone();
            load_s.insert(to.name().into(), seconds.into());
            // The mode itself is saved. Without this only the next wait is not told.
            let _ = self.save(to, by, load_s);
        }
        let about = json!({
            "to": to.name(),
            "was": state.mode.name(),
            "by": by.name(),
            "model": model_name(&self.strata(to)),
            "restarted": done.restarted,
            "seconds": seconds,
        });
        let about = about.as_object().cloned().unwrap_or_default();
        self.asker.audit("mode_switched", about);
        Switched {
            changed: true,
            seconds,
            ..done
        }
    }

    fn texts(&self) -> Texts {
        let unit = format!("{}/{STRATA}", self.place.unit_folder());
        [self.place.profile_file(), unit].map(|path| fs::read_to_string(path).ok())
    }

    /// Whether the server's files would change for these settings.
    fn changes(&self, strata: &Strata, [profile, unit]: &Texts) -> Result<bool, Refused> {
        let wanted = strata_profile(strata, self.place)?;
        let text = units::strata_unit(strata, self.place)?;
        Ok(profile_changed(&wanted, profile.as_deref()) || unit.as_ref() != Some(&text))
    }

    /// Writes the server's files for a mode, and returns whether one changed. Before setup made the
    /// unit there is no server to change.
    fn write(&self, mode: Mode) -> Result<bool, Refused> {
        let strata = self.strata(mode);
        let before = self.texts();
        if before[1].is_none() {
            // A run config that cannot be served is refused then, too.
            return strata_profile(&strata, self.place).map(|_| false);
        }
        if !self.changes(&strata, &before)? {
            return Ok(false);
        }
        write_strata_profile(&strata, self.place)?;
        let unit = units::strata_unit(&strata, self.place)?;
        units::write(self.place, &[(STRATA, unit)])?;
        Ok(self.texts() != before)
    }

    /// The state the server tells of its model, and none while it does not answer.
    fn now(&self, mode: Mode) -> Option<String> {
        Server::of(self.values, &self.strata(mode), self.place)?.now()
    }

    /// Restarts the server on the files there are now. `false` when systemd did not.
    ///
    /// A server that is off stays off, also one that was turned off a moment ago or is still stopping: a
    /// plain `restart` would start it. Only one that surely ended by itself is started by it.
    fn restart_server(&mut self) -> bool {
        let talk = &mut *self.asker;
        self.systemd.run(&["daemon-reload"], talk);
        let ended = self.systemd.down(STRATA) == Some(Down::ByItself);
        self.systemd.reset_failed(&[STRATA], talk);
        let verb = if ended { "restart" } else { "try-restart" };
        self.systemd.run(&[verb, STRATA], talk) == 0
    }

    /// Waits until the restarted server answers.
    fn answers(&self, mode: Mode) -> Came {
        let until = Instant::now() + self.place.server_wait;
        while self.now(mode).is_none() {
            if self.systemd.turned_off(STRATA) {
                return Came::Off;
            }
            if Instant::now() > until {
                return Came::Not;
            }
            thread::sleep(AGAIN);
        }
        Came::Back(Load::None)
    }

    /// Restarts the server on the new files, saves the mode and has the model loaded.
    ///
    /// It is loaded again when it was in memory before, and always for coding mode, whose work follows at
    /// once.
    fn restart(&mut self, to: Mode, by: By, state: &Saved, was_loaded: bool) -> Came {
        if !self.restart_server() {
            return Came::Not;
        }
        match self.answers(to) {
            Came::Back(_) => {}
            other => return other,
        }
        // From here on the settings and the server are of one mode, whatever becomes of the load.
        if self.save(to, by, state.load_s.clone()).is_err() {
            return Came::Not;
        }
        if !(was_loaded || to == Mode::Coding) {
            return Came::Back(Load::None);
        }
        if !self.load(to) {
            return self.gone();
        }
        // The server's own word: a load that outlasted the request goes on in it. One that does not answer
        // any more serves no mode.
        match self.now(to).as_deref() {
            None => self.gone(),
            Some("loaded") => Came::Back(Load::Done),
            Some(_) => Came::Back(Load::GoesOn),
        }
    }

    /// What became of a server that serves no longer. One that is being stopped takes its time.
    fn gone(&self) -> Came {
        let until = Instant::now() + self.place.server_wait;
        while self.systemd.state(STRATA) == "deactivating" && Instant::now() < until {
            thread::sleep(AGAIN);
        }
        match self.systemd.turned_off(STRATA) {
            true => Came::Off,
            false => Came::Not,
        }
    }

    /// Asks the server to load its model, if that fits beside what runs now, and returns whether it took
    /// that on.
    fn load(&mut self, mode: Mode) -> bool {
        let strata = self.strata(mode);
        let verdict = memory::check(&strata, self.place);
        let holds = |state: Option<String>| matches!(state.as_deref(), Some("loaded" | "loading"));
        if verdict.short() && !holds(self.now(mode)) {
            self.asker.audit("ram_refused", verdict.event("model load"));
            return false;
        }
        let server = Server::of(self.values, &strata, self.place);
        let asker = &*self.asker;
        server.is_some_and(|server| server.load(&|| asker.stopped()))
    }

    /// Puts the old mode back after a restart that failed, and returns whether that is certain.
    ///
    /// Only then the note of the switch goes. One that stays has the next switch make all of it right: a
    /// restart that systemd took can still leave the server down. A load that goes on counts as back. The
    /// note says that the server runs the old files, not that its model is in memory.
    fn put_back(&mut self, to: Mode, state: &Saved, was_loaded: bool) -> bool {
        let old = state.mode;
        // The new mode may be saved already. A note that cannot be written says so by what is there.
        let _ = self.note(to, state);
        if self.write(old).is_err() || !self.restart_server() {
            return false;
        }
        match self.answers(old) {
            Came::Back(_) if was_loaded && !(self.load(old) && self.now(old).is_some()) => {
                return false;
            }
            Came::Not => return false,
            // One that was turned off loads the old model when it is started.
            Came::Back(_) | Came::Off => {}
        }
        let settled = Saved {
            pending: None,
            ..state.clone()
        };
        let _ = settled.write(self.place);
        true
    }

    fn failed(&mut self, to: Mode, mode: Mode, back: bool) -> String {
        let about = json!({"to": to.name(), "was": mode.name()});
        let about = about.as_object().cloned().unwrap_or_default();
        self.asker.audit("mode_switch_failed", about);
        let (to, mode) = (to.name().to_owned(), mode.name().to_owned());
        let mut line = said("switch_failed", &[("to", to), ("mode", mode.clone())]);
        if !back {
            line = format!("{line} {}", said("switch_not_back", &[("mode", mode)]));
        }
        format!("{line} {}", said("switch_see_log", &[]))
    }

    /// Tells the user about the switch before it is made, and how long the load took the last time.
    fn tell(&mut self, to: Mode, served: &Strata, restarts: bool) {
        let name = ("to", to.name().to_owned());
        let line = if served.mode == Role::Remote {
            said("switch_told_remote", &[name])
        } else if restarts {
            let model = model_title(served).map(|title| format!(", {title}"));
            let waited = mode::load_seconds(self.place, to).filter(|&waited| waited != 0.0);
            let wait = match waited {
                Some(waited) => {
                    let seconds = ((waited / 5.0).round_ties_even() * 5.0).max(5.0);
                    said(
                        "switch_waits_about",
                        &[("seconds", format!("{seconds:.0}"))],
                    )
                }
                None => said("switch_waits_long", &[]),
            };
            let name = if to == Mode::Coding {
                "coding"
            } else {
                "usual"
            };
            let about = [
                ("name", name.to_owned()),
                ("model", model.unwrap_or_default()),
                ("wait", wait),
            ];
            said("switch_told_loads", &about)
        } else {
            said("switch_told", &[name])
        };
        self.asker.line(&line);
    }
}

/// What came of writing the server's files.
enum Begun {
    /// They are written, and whether the server must be restarted for them.
    Written(bool),
    /// Nothing was changed, and why.
    Not(String),
}

/// Whether a profile differs from the one on the disk in what the server must be restarted for.
fn profile_changed(wanted: &Map<String, Value>, now: Option<&str>) -> bool {
    let now = now.and_then(|now| serde_json::from_str::<Map<String, Value>>(now).ok());
    let rest = |profile: &Map<String, Value>| {
        let mut profile = profile.clone();
        profile.shift_remove(NO_RESTART);
        profile
    };
    now.is_none_or(|now| rest(&now) != rest(wanted))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_limit_on_thinking_alone_restarts_nothing() {
        let wanted = json!({"port": 1, "reasoning_budget_tokens": 512});
        let wanted = wanted.as_object().unwrap();
        for (now, changed) in [
            (Some(r#"{"reasoning_budget_tokens": 9, "port": 1}"#), false),
            (Some(r#"{"port": 1}"#), false),
            (Some(r#"{"port": 2}"#), true),
            (Some("[]"), true),
            (Some("{"), true),
            (None, true),
        ] {
            assert_eq!(profile_changed(wanted, now), changed, "{now:?}");
        }
    }
}
