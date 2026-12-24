//! The mode that all of Jarvis's programs share, as a request uses it: the request follows it, leaves a
//! coding mode that nobody used for long, and changes it when the model asks for that (`AgentModes` in
//! `jarvis_host/agentmodes.py`).

use std::cell::Cell;

use jarvis_services::{
    Mode, Place,
    lifecycle::Talk,
    mode::{self, By},
    sentence,
    switching::{Asker, Switched, Switcher},
    trouble,
};
use serde_json::{Map, Value};

use crate::{
    audit::Audit,
    request::{Mark, Modes},
};

/// Whether the voice service is in a request, which a switch would cut off.
pub type Busy = fn() -> bool;

pub struct Shared<'a> {
    pub place: &'a Place,
    /// The settings as they were read.
    pub values: &'a Map<String, Value>,
    pub busy: Busy,
}

impl Modes for Shared<'_> {
    fn current(&self) -> Mode {
        // The second profile never changes what the server serves, so it stays as it is.
        if self.place.sandbox {
            return Mode::Normal;
        }
        mode::current(self.place)
    }

    fn rest(&self, tell: &dyn Fn(&str), mark: &Mark<'_>) {
        if self.place.sandbox || !mode::is_idle(self.place, self.values) {
            return; // the request keeps its mark: no other switch gets between
        }
        mark.let_go();
        // A request that ended meanwhile used the mode. Once the user was told, the switch is made.
        let is_told = Cell::new(false);
        let tells = |line: &str| {
            is_told.set(true);
            tell(line);
        };
        let is_idle = || is_told.get() || mode::is_idle(self.place, self.values);
        let asks = Asks {
            busy: self.busy,
            tell: &tells,
            is_stopped: &|| mark.is_stopped() || !is_idle(),
            freed: &|| mark.hold(),
            audit: mark.audit,
        };
        // One that is not made leaves Jarvis as he was, and the next request asks again.
        let _ = asks.switch(self.place, self.values, Mode::Normal, By::Idle);
        mark.hold();
    }

    fn switch(&self, to: Mode, tell: &dyn Fn(&str), mark: &Mark<'_>) -> Result<(), String> {
        if self.place.sandbox {
            let mode = self.current().name();
            return Err(format!("This Jarvis stays in {mode} mode."));
        }
        mark.let_go(); // the request's own mark would refuse its switch
        let asks = Asks {
            busy: self.busy,
            tell,
            is_stopped: &|| mark.is_stopped(),
            freed: &|| mark.hold(),
            audit: mark.audit,
        };
        let done = asks.switch(self.place, self.values, to, By::Model);
        mark.hold();
        match done {
            Ok(done) if done.stopped => Err(sentence("switch_stopped", &[])),
            Ok(done) => done.error.map_or(Ok(()), Err),
            Err(why) => Err(why),
        }
    }

    fn used(&self) {
        if self.current() == Mode::Coding {
            let _ = mode::mark_used(self.place);
        }
    }
}

/// Who asks for a switch in the place of a user at a terminal.
pub struct Asks<'a> {
    pub busy: Busy,
    pub tell: &'a dyn Fn(&str),
    pub is_stopped: &'a dyn Fn() -> bool,
    /// Requests may begin again, and no other switch can yet.
    pub freed: &'a dyn Fn(),
    pub audit: &'a Audit<'a>,
}

impl Asks<'_> {
    /// Changes the mode. An error says which file could not be written.
    pub fn switch(
        mut self,
        place: &Place,
        values: &Map<String, Value>,
        to: Mode,
        by: By,
    ) -> Result<Switched, String> {
        let done = Switcher::new(place, values, &mut self).switch(to, by);
        done.map_err(|why| trouble(&why, &format!("{}/mode.json", place.state)))
    }
}

impl Talk for Asks<'_> {
    fn line(&mut self, line: &str) {
        (self.tell)(line);
    }

    fn warn(&mut self, line: &str) {
        (self.tell)(line);
    }
}

impl Asker for Asks<'_> {
    fn busy(&mut self) -> bool {
        (self.busy)()
    }

    fn stopped(&self) -> bool {
        (self.is_stopped)()
    }

    fn freed(&mut self) {
        (self.freed)();
    }

    fn audit(&mut self, event: &str, about: Map<String, Value>) {
        self.audit.record(event, about.into());
    }
}
