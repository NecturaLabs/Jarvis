//! `jarvisctl start`, `stop` and `restart`: the voice service and the model server.

use std::{
    fs,
    io::{self, Write},
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant, SystemTime},
};

use serde_json::{Map, Value};

use crate::{
    Refused,
    contract::said,
    loading::{Bar, interrupted},
    memory,
    mode::{self, NotHeld},
    place::Place,
    profile::write_strata_profile,
    python::trouble,
    strata::{Role, Strata, set},
    systemd::{Systemd, voice_job},
    unfinished,
    units::{self, JARVIS, SPEECH, STRATA},
};

/// Where a command says what it did.
pub trait Talk {
    /// Prints a line of the answer as it is.
    fn line(&mut self, line: &str);
    /// Prints a line about something that went wrong, for `jarvis`.
    fn warn(&mut self, line: &str);

    /// Prints what a program said that failed, as it is, where warnings go.
    fn trouble(&mut self, text: &str) {
        self.warn(text);
    }

    /// Prints a line of the answer, for `jarvis`.
    fn say(&mut self, line: &str) {
        self.say_of("jarvis", line);
    }

    /// Prints a line of the answer that is about something else.
    fn say_of(&mut self, who: &str, line: &str) {
        self.line(&format!("{who}: {line}"));
    }

    /// Prints that something is done or, with the reason, that it could not be. A terminal may show
    /// the first word in colour.
    fn check(&mut self, what: &str, failed: Option<&str>) {
        match failed {
            None => self.line(&format!("ok   {what}")),
            Some(why) => self.line(&format!("FAIL {what}  -> {why}")),
        }
    }

    /// Prints something the user should know.
    fn note(&mut self, line: &str) {
        self.line(&format!("note {line}"));
    }
}

/// Writes one event to the audit log: its name and what it holds.
pub type Audit<'a> = &'a dyn Fn(&str, Map<String, Value>);

/// The commands that start and stop Jarvis's units.
pub struct Lifecycle<'a> {
    place: &'a Place,
    systemd: Systemd<'a>,
    talk: &'a mut dyn Talk,
    audit: Audit<'a>,
    waiting: Option<Waiting<'a>>,
}

/// How `start` waits on a terminal until the model is loaded.
pub struct Waiting<'a> {
    /// Asks the model server whether the model is loaded.
    pub loaded: &'a dyn Fn(&Strata) -> bool,
    /// Where the progress is drawn.
    pub screen: Box<dyn Write + Send>,
    /// Whether the user has had enough of it.
    pub interrupted: Arc<AtomicBool>,
    pub most: Duration,
    pub pause: Duration,
}

impl<'a> Waiting<'a> {
    /// Waits ten minutes at most, and until Ctrl+C.
    pub fn on_terminal(loaded: &'a dyn Fn(&Strata) -> bool) -> Self {
        Self {
            loaded,
            screen: Box::new(io::stderr()),
            interrupted: interrupted(),
            most: Duration::from_secs(600),
            pause: Duration::from_secs(1),
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Action {
    Start,
    Stop,
    Restart,
}

impl Action {
    fn name(self) -> &'static str {
        match self {
            Self::Start => "start",
            Self::Stop => "stop",
            Self::Restart => "restart",
        }
    }
}

/// Restarts the voice service if it runs, for a setting that changed. Returns `false`, and says so,
/// when it runs on the old settings.
///
/// A model server that is off stays off. With `wait` off it returns once systemd took the restart, as
/// the voice service itself needs, which would be ended while it waits.
pub fn restart_running_voice(place: &Place, talk: &mut dyn Talk, wait: bool) -> bool {
    let systemd = Systemd { place };
    if systemd.state(JARVIS) != "active" {
        return true;
    }
    // Each restart counts for the limit of starts, and a few settings changed in a row reach it.
    systemd.run(&["reset-failed", JARVIS], talk);
    let mut args = Vec::from_iter((!wait).then_some("--no-block"));
    args.extend(voice_job(place, "restart", systemd.runs(STRATA)));
    let done = systemd.run(&args, talk) == 0;
    if !done {
        talk.warn(&said("voice_on_old_settings", &[]));
    }
    done
}

/// Whether a file of the model server was written after it started.
pub(crate) fn changed_since(place: &Place, started: SystemTime) -> bool {
    let unit = format!("{}/{STRATA}", place.unit_folder());
    let written = |path: String| fs::metadata(path).and_then(|found| found.modified()).ok();
    let files = [place.profile_file(), unit];
    files.into_iter().filter_map(written).any(|at| at > started)
}

impl<'a> Lifecycle<'a> {
    pub fn new(place: &'a Place, talk: &'a mut dyn Talk, audit: Audit<'a>) -> Self {
        Self {
            place,
            systemd: Systemd { place },
            talk,
            audit,
            waiting: None,
        }
    }

    /// Has `start` show how far the model is loaded and wait for it.
    #[must_use]
    pub fn waiting(mut self, waiting: Waiting<'a>) -> Self {
        self.waiting = Some(waiting);
        self
    }

    /// Starts both services, unless the model would take memory that another program needs. Returns
    /// the exit code.
    pub fn start(&mut self) -> i32 {
        let strata = match self.served() {
            Ok(strata) => strata,
            Err(why) => return self.unread(&why),
        };
        if strata.mode != Role::Local {
            return self.split(Action::Start, &strata);
        }
        if !self.systemd.runs(STRATA) && self.no_room(&strata, "start") {
            self.talk.warn("nothing was started");
            return 1;
        }
        self.systemd.reset_failed(&[STRATA, JARVIS], self.talk);
        let code = self.systemd.run(&["start", STRATA, JARVIS], self.talk);
        if let Some(waiting) = self.waiting.take().filter(|_| code == 0) {
            self.wait_for_model(waiting, &strata);
        }
        self.say_both();
        match code {
            0 => i32::from(self.not_started(&strata, "start")),
            code => code,
        }
    }

    /// Shows the load of the model until it is there or cannot come. Whatever ends the wait, the
    /// model goes on loading.
    fn wait_for_model(&mut self, waiting: Waiting<'_>, strata: &Strata) {
        let until = Instant::now() + waiting.most;
        let expected = mode::load_seconds(self.place, mode::current(self.place));
        let bar = Bar::of_server(self.place, expected, waiting.screen);
        let ended = loop {
            if waiting.interrupted.load(Ordering::Relaxed) {
                break Some("wait_ended");
            }
            if Instant::now() >= until {
                break Some("still_loading");
            }
            // Only the voice service asks for the model: with either stopped, none comes.
            let run = self.systemd.runs(STRATA) && self.systemd.runs(JARVIS);
            if !run || (waiting.loaded)(strata) {
                break None;
            }
            let next = Instant::now() + waiting.pause;
            while Instant::now() < next && !waiting.interrupted.load(Ordering::Relaxed) {
                thread::sleep(waiting.pause.min(Duration::from_millis(50)));
            }
        };
        drop(bar);
        if let Some(why) = ended {
            self.talk.say(&said(why, &[]));
        }
    }

    /// Stops the voice service, then the model server, which frees the model. Returns the exit
    /// code. Also when the settings are refused, for what runs is no matter of theirs.
    pub fn stop(&mut self) -> i32 {
        if let Err(why) = unfinished::turned_off(self.place) {
            let why = trouble(&why, &unfinished::file(self.place));
            self.talk.warn(&said("may_start_again", &[("why", why)]));
        }
        if self.place.sandbox {
            let code = self.systemd.run(&["stop", JARVIS], self.talk);
            let state = self.systemd.state(JARVIS);
            self.talk.say(&said("server_shared", &[("state", state)]));
            return code;
        }
        let strata = match self.served() {
            Ok(strata) => strata,
            Err(why) => return self.stop_what_runs(&why),
        };
        if strata.mode != Role::Local {
            return self.split(Action::Stop, &strata);
        }
        let code = self.systemd.run(&["stop", JARVIS, STRATA], self.talk);
        self.say_both();
        code
    }

    /// Stops both services without the settings, which would say which of them is on this computer.
    fn stop_what_runs(&mut self, why: &Refused) -> i32 {
        let mut args = vec!["stop"];
        let units = [JARVIS, STRATA].into_iter();
        args.extend(units.filter(|unit| self.systemd.state(unit) != "inactive"));
        let code = match args.len() {
            1 => 0,
            _ => self.systemd.run(&args, self.talk),
        };
        match code {
            0 => {
                let about = [("why", why.0.clone())];
                self.talk.warn(&said("stopped_all_the_same", &about));
            }
            _ => self.talk.warn(&why.0),
        }
        self.say_both();
        code
    }

    /// Restarts the voice service, and the model server too when its settings changed since it
    /// started. Returns the exit code.
    ///
    /// Settings that are refused stop nothing: the voice service would not start with them again.
    ///
    /// The server's files are written from the settings first. One that needs no restart keeps its
    /// model. No switch of modes is made meanwhile, and no request begins until the server is back.
    /// The user asked for this restart, so it is made even while a request is answered, and says
    /// that it cut one off. It is also made when the locks cannot be opened, but not while
    /// another program holds the mode's lock.
    pub fn restart(&mut self) -> i32 {
        let strata = match self.served() {
            Ok(strata) => strata,
            Err(why) => {
                let code = self.unread(&why);
                self.talk.warn("nothing was restarted");
                return code;
            }
        };
        if self.place.sandbox {
            return self.restart_voice();
        }
        if strata.mode != Role::Local {
            return self.split(Action::Restart, &strata);
        }
        self.systemd.reset_failed(&[STRATA, JARVIS], self.talk);
        let server = self.restart_server(&strata);
        let (code, changed, cut) = match server {
            Some(done) => done,
            None => return 1,
        };
        let code = if code == 0 {
            self.restart_voice()
        } else {
            code
        };
        let state = self.systemd.state(JARVIS);
        let server = if changed {
            ", model server restarted"
        } else {
            ""
        };
        self.talk.say(&format!("{state}{server}"));
        if cut {
            self.talk.say(&said("request_cut", &[]));
        }
        code
    }

    /// Restarts the model server if its files are newer than it, else makes sure that it runs.
    ///
    /// Returns the exit code, whether it was restarted and whether that cut off a request, or
    /// `None` when the voice service is not to be restarted either.
    fn restart_server(&mut self, strata: &Strata) -> Option<(i32, bool, bool)> {
        let held = match mode::lock(self.place) {
            Err(NotHeld::Busy(why)) => {
                self.talk.warn(&why.0);
                return None;
            }
            Err(NotHeld::File(error)) => Err(error),
            Ok(lock) => Ok(lock),
        };
        let locks = held.and_then(|lock| Ok((mode::nobody_answering(self.place)?, lock)));
        let free = match &locks {
            Ok((nobody, _)) => nobody.is_some(),
            Err(error) => {
                let why = error.to_string();
                let why = why.split(" (os error").next().unwrap_or_default();
                self.talk.say(&said("without_lock", &[("why", why.into())]));
                true
            }
        };
        self.refresh();
        let started = self.systemd.started(STRATA);
        let changed = started.is_some_and(|started| changed_since(self.place, started));
        if (started.is_none() || changed) && self.no_room(strata, "restart") {
            self.talk.warn("nothing was restarted");
            return None;
        }
        let verb = if changed { "restart" } else { "start" };
        let code = self.systemd.run(&[verb, STRATA], self.talk);
        if code == 0 && self.not_started(strata, "restart") {
            self.talk.warn(&said("voice_not_restarted", &[]));
            return None;
        }
        Some((code, changed, changed && !free))
    }

    /// Writes the model server's files from the settings as they are now. Files that say the same
    /// keep their time. Before setup made the unit nothing is written, and the voice service's unit
    /// never is: it names the Jarvis that setup ran from.
    fn refresh(&mut self) {
        let written = (|| {
            let strata = self.served()?;
            let unit = format!("{}/{STRATA}", self.place.unit_folder());
            let here = strata.mode == Role::Local && set(&strata.run_config).is_some();
            if !here || !Path::new(&unit).is_file() {
                return Ok(false);
            }
            self.write_server(&strata).map(|()| true)
        })();
        match written {
            Ok(true) => {
                self.systemd.run(&["daemon-reload"], self.talk);
            }
            Ok(false) => {}
            Err(why) => self.settings_left(&why),
        }
    }

    fn write_server(&self, strata: &Strata) -> Result<(), Refused> {
        write_strata_profile(strata, self.place)?;
        let text = units::strata_unit(strata, self.place)?;
        units::write(self.place, &[(STRATA, text)])?;
        Ok(())
    }

    /// Restarts the voice service, and the speech process it uses if that runs.
    fn restart_voice(&mut self) -> i32 {
        self.systemd.reset_failed(&[JARVIS], self.talk);
        let speech = format!("{}/{SPEECH}", self.place.unit_folder());
        if Path::new(&speech).is_file() {
            self.systemd.run(&["try-restart", SPEECH], self.talk);
        }
        self.systemd.run(&["restart", JARVIS], self.talk)
    }

    /// A Jarvis whose model server is on another computer: only one of the units is here.
    fn split(&mut self, action: Action, strata: &Strata) -> i32 {
        let remote = strata.mode == Role::Remote;
        let unit = if remote { JARVIS } else { STRATA };
        let loads = !remote && (action == Action::Restart || !self.systemd.runs(unit));
        if action != Action::Stop {
            if loads && self.no_room(strata, action.name()) {
                self.talk.warn("nothing was changed");
                return 1;
            }
            match self.prepare_split(action, strata) {
                Ok(0) => {}
                Ok(_) => return 1,
                Err(why) => {
                    self.talk.warn(&why.0);
                    return 1;
                }
            }
            self.systemd.reset_failed(&[unit], self.talk);
        }
        let code = match (remote, action) {
            (true, Action::Restart) => self.restart_voice(),
            _ => self.systemd.run(&[action.name(), unit], self.talk),
        };
        let state = self.systemd.state(unit);
        if remote {
            self.talk.say(&state);
        } else {
            self.talk.say_of("Strata backend", &state);
        }
        if code != 0 || action == Action::Stop || remote {
            return code;
        }
        i32::from(self.not_started(strata, action.name()))
    }

    /// Brings the one unit up to date. Returns the exit code of systemd's reload.
    fn prepare_split(&mut self, action: Action, strata: &Strata) -> Result<i32, Refused> {
        let remote = strata.mode == Role::Remote;
        if !remote && action != Action::Restart {
            return Ok(0);
        }
        let lock = (!remote).then(|| mode::lock(self.place)).transpose();
        let written = match lock {
            Err(NotHeld::Busy(why)) => return Err(why),
            Err(NotHeld::File(error)) => Err(Refused(error.to_string())),
            Ok(_held) if remote => self.write_client(),
            Ok(_held) => self.write_server(strata),
        };
        written.map_err(|_| {
            let unit = if remote { JARVIS } else { STRATA };
            Refused(said("unit_not_prepared", &[("unit", unit.into())]))
        })?;
        Ok(self.systemd.run(&["daemon-reload"], self.talk))
    }

    /// Writes the voice service's unit anew if it still needs a model server here.
    fn write_client(&self) -> Result<(), Refused> {
        let voice = format!("{}/{JARVIS}", self.place.unit_folder());
        if Path::new(&voice).is_file() {
            let text = fs::read_to_string(&voice);
            let text = text.map_err(|error| Refused(error.to_string()))?;
            if text.contains(STRATA) {
                let text = units::jarvis_unit(self.place, true, 0)?;
                units::write(self.place, &[(JARVIS, text)])?;
            }
        }
        Ok(())
    }

    /// `[strata]` in the mode Jarvis is in, as the settings are now.
    fn served(&self) -> Result<Strata, Refused> {
        let settings = self.place.settings()?;
        Ok(Strata::of(&settings.values, mode::current(self.place)))
    }

    /// Says why the model must not be loaded now, if so. What the server that runs holds counts as
    /// free: a restart gives it back first.
    fn no_room(&mut self, strata: &Strata, action: &str) -> bool {
        let verdict = memory::check(strata, self.place);
        if !verdict.short() {
            return false;
        }
        (self.audit)("ram_refused", verdict.event(action));
        self.talk.warn(&verdict.why());
        true
    }

    /// Says so when the model server does not run though systemd took the start. That is how it
    /// goes when a condition of a unit fails: the memory check, or a model's file that is not there.
    fn not_started(&mut self, strata: &Strata, action: &str) -> bool {
        if self.systemd.runs(STRATA) {
            return false;
        }
        self.talk.warn(&said("server_not_started", &[]));
        self.no_room(strata, action);
        true
    }

    fn say_both(&mut self) {
        let (voice, server) = (self.systemd.state(JARVIS), self.systemd.state(STRATA));
        self.talk.say(&format!("{voice}, model server: {server}"));
    }

    fn settings_left(&mut self, why: &Refused) {
        self.talk
            .say(&said("settings_left", &[("why", why.0.clone())]));
    }

    fn unread(&mut self, why: &Refused) -> i32 {
        self.talk.warn(&why.0);
        2
    }
}
