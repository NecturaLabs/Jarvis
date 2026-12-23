//! `jarvisctl start`, `stop` and `restart`. The work itself is in `jarvis_services::lifecycle`.

use std::{
    cell::RefCell,
    io::{self, IsTerminal as _},
    path::Path,
};

use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_services::{
    Strata,
    lifecycle::{Audit, Lifecycle, Talk as _, Waiting},
    mode,
};
use serde_json::{Map, Value};

use crate::{change::Call, door::Answer, line::Asked, server::Server, shown::said};

/// The settings, as far as a command reads them.
type Values = Map<String, Value>;

#[derive(Clone, Copy, PartialEq)]
enum Action {
    Start,
    Stop,
    Restart,
}

/// Does it. Without settings, as when they are refused, nothing is waited for.
pub fn answer(call: Call, asked: &Asked, values: &Values) -> Answer {
    let action = match asked.command {
        "start" => Action::Start,
        "stop" => Action::Stop,
        _ => Action::Restart,
    };
    // The one that is waited for on a terminal.
    let watches = action == Action::Start && !call.agent && io::stderr().is_terminal();
    let is_local = values
        .get("strata")
        .is_some_and(|strata| strata["mode"] == "local");
    let server = (watches && is_local).then(|| {
        let strata = Strata::of(values, mode::current(&call.place));
        Server::of(values, &strata, &call.place)
    });
    call.goes(move |call| call.apart(|call| done(call, action, server.as_ref())))
}

/// Does it and returns the exit code.
fn done(call: &mut Call, action: Action, server: Option<&Server>) -> u8 {
    let place = call.place.clone();
    let loaded = |_: &Strata| {
        let state = server.and_then(Server::state);
        state.as_deref() == Some("loaded")
    };
    audited(call, |call, audit| {
        let mut lifecycle = Lifecycle::new(&place, call, audit);
        if server.is_some() {
            lifecycle = lifecycle.waiting(Waiting::on_terminal(&loaded));
        }
        match action {
            Action::Start => lifecycle.start(),
            Action::Stop => lifecycle.stop(),
            Action::Restart => lifecycle.restart(),
        }
    })
}

/// Does work that writes down what it did, and returns its exit code. What could not be written down
/// is said at the end.
pub fn audited(call: &mut Call, work: impl FnOnce(&mut Call, Audit<'_>) -> i32) -> u8 {
    let place = call.place.clone();
    let unnoted = RefCell::new(None);
    let audit = |name: &str, about: Values| {
        let mut event = Map::from_iter([("event".to_owned(), name.into())]);
        event.extend(about);
        // The user's own folder may be reached by a link, as when it lies on another drive.
        let state = Path::new(&place.state);
        let state = &state.canonicalize().unwrap_or_else(|_| state.to_owned());
        let rules = Rules::default();
        if let Err(why) = (AuditLog { state, rules }).record(&event.into()) {
            unnoted.borrow_mut().get_or_insert(why.to_string());
        }
    };
    let code = work(call, &audit);
    if let Some(why) = unnoted.take() {
        call.warn(&said("audit_failed", &[("why", &why)]));
    }
    u8::try_from(code).unwrap_or(1)
}
