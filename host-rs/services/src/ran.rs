//! Which services ran before an update, and which of them it still has to bring back.
//!
//! A model server that does not come back after Strata's own update looks like one the user turned
//! off. So what runs is noted before a step stops anything, and the next step goes by the note.

use std::path::Path;

use crate::{
    checkout::root,
    contract::of_updates,
    mode,
    steps::{State, Steps, Trouble},
    systemd::voice_job,
    unfinished::Unfinished,
    units::{JARVIS, STRATA},
};

/// The two an update waits for: the unit, the updated Jarvis's name for it, and what people read.
const UNITS: [(&str, &str, &str); 2] = [
    (STRATA, "strata", "the_server"),
    (JARVIS, "voice", "the_voice"),
];

/// For each of [`UNITS`], whether it is one of those meant.
type Which = [bool; 2];

const NONE: Which = [false; 2];

#[derive(Clone, Copy, Debug, Default)]
pub struct Ran {
    ran: Which,
    /// Those of them that ran as [`Ran::note`] looked.
    active: Which,
    /// Stopped by a step, and not seen to answer since.
    owed: Which,
    /// Those of them that did not run after that step.
    away: Which,
}

impl Ran {
    /// Whether the model server ran.
    pub fn server(&self) -> bool {
        self.ran[0]
    }

    pub fn voice(&self) -> bool {
        self.ran[1]
    }

    /// Goes by the note of an update that was cut short: what it stopped is owed, unless the
    /// computer started since, which starts what is to run by itself.
    pub fn go_by(&mut self, left: &Unfinished) {
        self.ran = these(|at| left.ran.iter().any(|name| name == UNITS[at].1));
        if left.is_of_this_start() {
            self.owe_all();
        }
    }

    /// The services that ran, by the names the note has for them.
    pub fn names(&self) -> Vec<&'static str> {
        let ran = UNITS.iter().zip(self.ran);
        ran.filter_map(|((_, name, _), ran)| ran.then_some(*name))
            .collect()
    }

    /// Notes what runs, before a step stops it.
    ///
    /// What an earlier step left off ran, and so did what crashed since that step. A service that
    /// ran after it and is stopped now is off: hours can pass between two steps, and somebody
    /// stopped it.
    pub fn note(&mut self, steps: &mut Steps<'_>, within: &Path) -> Result<(), Trouble> {
        let (mut ran, mut active) = (NONE, NONE);
        for (at, (unit, ..)) in UNITS.iter().enumerate() {
            let state = steps.state(within, unit)?;
            active[at] = state == State::Active;
            ran[at] = match state {
                State::Active => true,
                State::Inactive => self.away[at],
                State::Failed => self.away[at] || self.ran[at],
            };
        }
        (self.ran, self.active) = (ran, active);
        Ok(())
    }

    /// Whether the model server ran and does not run now, so it is to be started.
    ///
    /// One that ran as [`Ran::note`] looked and is off now was stopped by somebody: it stays off,
    /// and from here on it is one that did not run. One that an earlier step left off, or that
    /// failed, still ran.
    pub fn server_is_down(&mut self, steps: &mut Steps<'_>, within: &Path) -> bool {
        if !self.ran[0] {
            return false;
        }
        let state = steps.settled(within, STRATA);
        if self.active[0] && state == Some(State::Inactive) {
            (self.ran[0], self.owed[0]) = (false, false);
        }
        self.ran[0] && state != ACTIVE
    }

    /// Notes that this step starts the model server itself: from here on, nobody stopped one that
    /// is off.
    pub fn server_is_started(&mut self) {
        self.active[0] = false;
    }

    /// Owes every service that ran, from before a step stops the first of them.
    pub fn owe_all(&mut self) {
        (self.owed, self.away) = (self.ran, self.ran);
    }

    /// Owes nothing: each one that ran answers, or it was said that one does not.
    pub fn owe_nothing(&mut self) {
        (self.owed, self.away) = (NONE, NONE);
    }

    /// Owes only these, once a step has started again what it stopped.
    fn owe(&mut self, steps: &mut Steps<'_>, within: &Path, which: Which) {
        self.owed = which;
        self.away = these(|at| which[at] && steps.settled(within, UNITS[at].0) != ACTIVE);
    }

    /// Starts what a step stopped. From then on, one that is off was stopped by somebody.
    pub fn started_again(&mut self, steps: &mut Steps<'_>, within: &Path) {
        start(steps, within, self.owed);
        self.owe(steps, within, self.owed);
    }

    /// Waits for what a step started again, and owes what does not answer. Returns whether all do.
    ///
    /// A started unit can still be skipped by its memory check, so `systemctl start` is no proof.
    ///
    /// # Errors
    ///
    /// The user stopped the update.
    pub fn look(
        &mut self,
        steps: &mut Steps<'_>,
        within: &Path,
        checkout: &Path,
    ) -> Result<bool, Trouble> {
        let owed = self.owed;
        let left = these(|at| owed[at] && !is_back(steps, within, checkout, at));
        if steps.ways.stopped() {
            return Err(Trouble::Stopped);
        }
        self.owe(steps, within, left);
        Ok(left == NONE)
    }

    /// Says which of those that ran do not run now.
    pub fn missing(&self, steps: &mut Steps<'_>, within: &Path) -> Option<String> {
        left_off(these(|at| {
            self.ran[at] && steps.settled(within, UNITS[at].0) != ACTIVE
        }))
    }

    /// Tries what an earlier step still owes once more. One that ran after that step and that
    /// somebody stopped since is left off. While another command holds the lock of the mode nothing
    /// is started, and what is off is named all the same.
    ///
    /// `why` is what else failed, which is said first.
    ///
    /// # Errors
    ///
    /// A service that ran does not answer.
    pub fn bring_back(&mut self, steps: &mut Steps<'_>, why: Option<&str>) -> Result<(), Trouble> {
        let home = steps.place.folders.home.clone();
        let owed = these(|at| {
            let off =
                |steps: &mut Steps<'_>| steps.settled(&home, UNITS[at].0) == Some(State::Inactive);
            self.owed[at] && (self.away[at] || !off(steps))
        });
        if owed == NONE {
            return Ok(());
        }
        let checkout = root(steps.place)?;
        let mut why = why.map(str::to_owned);
        match mode::lock(steps.place) {
            Ok(_no_switch) => start(steps, &home, owed),
            Err(held) => {
                let held = Trouble::from(held).to_string();
                why = Some(match why {
                    Some(why) if why != held => format!("{why}; {held}"),
                    _ => held,
                });
            }
        }
        let left = these(|at| owed[at] && !is_back(steps, &home, &checkout, at));
        if let Some(left) = left_off(left) {
            let why = why.map_or_else(|| left.clone(), |why| format!("{why}; {left}"));
            return Err(Trouble::NotRunning(of_updates(
                "doctor_says",
                &[("why", &why)],
            )));
        }
        self.owe_nothing();
        Ok(())
    }
}

const ACTIVE: Option<State> = Some(State::Active);

fn these(mut which: impl FnMut(usize) -> bool) -> Which {
    [which(0), which(1)]
}

/// Starts each by itself, so that one that fails does not hold the other back. A failure is said.
fn start(steps: &mut Steps<'_>, within: &Path, which: Which) {
    let voice = voice_job(steps.place, "start", which[0]);
    for (at, (unit, ..)) in UNITS.iter().enumerate() {
        if !which[at] {
            continue;
        }
        let started = steps.clear_failed(within, unit).and_then(|()| match at {
            0 => steps.systemctl(within, &["start", unit]),
            _ => steps.systemctl(within, &voice),
        });
        if let Err(why) = started {
            let about = [("unit", *unit), ("why", &*why.to_string())];
            steps.talk.warn(&of_updates("not_started_again", &about));
        }
    }
}

/// Whether a unit that was just started runs and answers.
fn is_back(steps: &mut Steps<'_>, within: &Path, checkout: &Path, at: usize) -> bool {
    let (unit, phase, _) = UNITS[at];
    // Its memory check skipped it, say.
    let is_off = matches!(
        steps.settled(within, unit),
        Some(State::Inactive | State::Failed)
    );
    !is_off && steps.updated(checkout, &["ready", phase]).is_ok()
}

fn left_off(which: Which) -> Option<String> {
    let name = |at: usize| of_updates(UNITS[at].2, &[]);
    let what = match which {
        NONE => return None,
        [true, true] => of_updates("both", &[("one", &name(0)), ("other", &name(1))]),
        [server, _] => name(usize::from(!server)),
    };
    Some(of_updates("left_off", &[("what", &what)]))
}
