//! `jarvisctl model` and `jarvisctl profile`: they show which mode and profile Jarvis is in, or switch.
//!
//! What a switch needs is known before it begins.

use std::{
    fs,
    io::{self, IsTerminal as _},
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_services::{
    Mode, Place, Role, Strata,
    lifecycle::Talk,
    loading::Bar,
    mode::{self, By, MODES},
    model_name, model_title, profiles, sentence, signals,
    switching::{Asker, Switcher},
    systemd::Systemd,
    trouble,
    units::STRATA,
};
use serde_json::{Map, Value};

use crate::{
    change::Call,
    control,
    door::{Answer, Done, Undone},
    line::{Asked, LINE, filled},
    server::Server,
    status::Settings,
};

/// How long the voice service has to say whether it is in a request, and of which profile it is.
const BUSY: Duration = Duration::from_secs(1);
const WAIT: Duration = Duration::from_secs(10);
/// The exit code of a command that the user stopped.
const STOPPED: u8 = 130;

type Values = Map<String, Value>;

/// Shows the modes with their models, or puts Jarvis in one of them.
pub fn model(asked: &Asked, agent: bool, settings: &Settings, place: &Place) -> Done {
    let call = Call::new(asked, agent, &settings.notes, place);
    let values = settings.values.clone();
    let Some(to) = asked.value("mode") else {
        let lines = shown(&values, place);
        return Ok(call.goes(move |call| {
            lines.iter().for_each(|line| call.line(line));
            0
        }));
    };
    let to = Mode::named(to).ok_or_else(Undone::fault)?;
    let place = place.clone();
    Ok(call.goes(move |call| {
        // From here on Ctrl+C and a closed terminal are only noted: a switch is made whole.
        let stopped = signals::stop().unwrap_or_default();
        let done = call.apart(|call| {
            let mut asks = Asks {
                call,
                values: &values,
                place: &place,
                stopped,
            };
            Switcher::new(&place, &values, &mut asks).switch(to, By::Owner)
        });
        match done {
            Err(why) => {
                let path = format!("{}/mode.json", place.state);
                call.warn(&trouble(&why, &path));
                1
            }
            Ok(done) if done.stopped => {
                call.warn(&sentence("switch_stopped", &[]));
                STOPPED
            }
            Ok(done) => {
                call.line(&done.line(&values));
                u8::from(done.error.is_some())
            }
        }
    }))
}

/// Whether the voice service is in a request.
pub fn busy() -> bool {
    let state = control::send("status", BUSY).and_then(|mut said| said.remove("state"));
    let state = state.as_ref().and_then(Value::as_str);
    matches!(state, Some("listening" | "thinking" | "speaking"))
}

/// Who asks at a terminal.
struct Asks<'a> {
    call: &'a mut Call,
    values: &'a Values,
    place: &'a Place,
    /// Whether the user has had enough of it.
    stopped: Arc<AtomicBool>,
}

impl Talk for Asks<'_> {
    fn line(&mut self, line: &str) {
        self.call.line(line);
    }

    fn warn(&mut self, line: &str) {
        self.call.warn(line);
    }
}

impl Asker for Asks<'_> {
    fn busy(&mut self) -> bool {
        busy()
    }

    fn stopped(&self) -> bool {
        self.stopped.load(Ordering::Relaxed)
    }

    fn loading(&mut self, to: Mode) -> Option<Bar> {
        let expected = mode::load_seconds(self.place, to);
        let shows = !self.call.agent && io::stderr().is_terminal();
        shows.then(|| Bar::of_server(self.place, expected, Box::new(io::stderr())))
    }

    fn audit(&mut self, event: &str, about: Values) {
        let mut line = Map::from_iter([("event".to_owned(), event.into())]);
        line.extend(about);
        if event != "ram_refused" {
            line.insert("via".into(), "cli".into());
        }
        self.call.audit(self.values, &Value::Object(line));
    }
}

/// Which mode Jarvis is in, and the model of each.
fn shown(values: &Values, place: &Place) -> Vec<String> {
    let said = |name: &str, about: &[(&str, &str)]| filled(&LINE.model[name], about);
    let usual = Strata::of(values, Mode::Normal);
    let now = mode::current(place);
    let server = Server::of(values, &usual, place);
    match usual.mode {
        Role::Local => {}
        Role::Backend => return vec![server.look().line()],
        Role::Remote => {
            let looked = server.look();
            let context = grouped(looked.context().unwrap_or(usual.context));
            return vec![
                said("far_mode", &[("mode", now.name())]),
                looked.line(),
                said("far_context", &[("context", &context)]),
                said("far_how", &[]),
            ];
        }
    }
    let runs = Systemd { place }.state(STRATA) == "active";
    let state = runs.then(|| server.state()).flatten();
    let state = state.unwrap_or_else(|| said("off", &[]));
    let mut lines = vec![said("mode", &[("mode", now.name()), ("state", &state)])];
    for mode in MODES {
        let served = Strata::of(values, mode);
        let name = model_title(&served).unwrap_or_else(|| model_name(&served));
        let mark = if mode == now { "*" } else { " " };
        let context = grouped(served.context);
        let about = [
            ("mark", mark),
            ("mode", mode.name()),
            ("name", &name),
            ("context", &context),
        ];
        lines.push(said("one", &about));
        lines.push(said("purpose", &[("purpose", mode.purpose())]));
    }
    let real = |path: &str| fs::canonicalize(path).unwrap_or_else(|_| path.into());
    let own = &usual.coding_run_config;
    if matches!(&**own, "" | ".") || real(own) == real(&usual.run_config) {
        lines.push(said("no_own", &[]));
    }
    let after = values["coding"]["back_after_s"].as_f64().unwrap_or(0.0);
    if now == Mode::Coding && after != 0.0 {
        let minutes = format!("{:.0}", (after / 60.0).round_ties_even());
        lines.push(said("back", &[("minutes", &minutes)]));
    }
    lines.push(said("how", &[]));
    lines
}

/// A number with a comma before each three digits.
fn grouped(number: u64) -> String {
    let digits = number.to_string();
    let mut shown = String::new();
    for (at, digit) in digits.char_indices() {
        if at > 0 && (digits.len() - at).is_multiple_of(3) {
            shown.push(',');
        }
        shown.push(digit);
    }
    shown
}

/// Shows the profile, or switches it and has the voice service restart into the new one.
///
/// Asked again for the one that is chosen, it finishes a switch that the service has not followed.
pub fn profile(asked: &Asked, agent: bool, place: &Place) -> Answer {
    let call = Call::new(asked, agent, &[], place);
    // The line takes no other name.
    let named = |name| {
        [profiles::LIVE, profiles::SANDBOX]
            .into_iter()
            .find(|one| *one == name)
    };
    let to = asked.value("name").and_then(named);
    call.goes(move |call| {
        let code = switch_profile(call, to);
        call.fields = profiles::told(&call.place);
        code
    })
}

fn switch_profile(call: &mut Call, to: Option<&'static str>) -> u8 {
    let place = call.place.clone();
    let chosen = profiles::chosen(&place);
    // The service is the record of where Jarvis runs. One that was busy, or whose note could not be
    // written, has not followed the last switch.
    let reply = control::send("status", WAIT).filter(|reply| reply.get("ok") == Some(&true.into()));
    let running = reply.and_then(|mut reply| reply.remove("profile"));
    let behind = running
        .as_ref()
        .and_then(Value::as_str)
        .filter(|one| *one != chosen);
    let shown = |profile: &str| sentence("profile_shown", &[("profile", profile.to_owned())]);
    let to = match to {
        Some(to) if to != chosen || behind.is_some() => to,
        _ => {
            let behind =
                behind.map(|one| sentence("profile_behind", &[("running", one.to_owned())]));
            call.line(&(shown(chosen) + &behind.unwrap_or_default()));
            return 0;
        }
    };
    let mut noted = Ok(());
    if to != chosen {
        let mut audit = |state: &Path, event: &Value| {
            let rules = Rules::default();
            if let Err(why) = (AuditLog { state, rules }).record(event) {
                noted = Err(why);
            }
        };
        if let Err(why) = profiles::choose(&place, to, "cli", &mut audit) {
            let about = [("to", to.to_owned()), ("why", why)];
            call.warn(&sentence("profile_not_switched", &about));
            return 1;
        }
    }
    let applied = apply(call, &place, to);
    call.line(&shown(to));
    if let Err(why) = &noted {
        call.warn(&crate::shown::said(
            "not_audited",
            &[("why", &why.to_string())],
        ));
    }
    let code = match applied {
        Ok(None) => 0,
        Ok(Some(later)) => {
            call.line(&later);
            0
        }
        Err(why) => {
            call.warn(&why);
            1
        }
    };
    code.max(u8::from(noted.is_err()))
}

/// Restarts the voice service into the new profile without cutting off a request: now, or once it is
/// idle, which is what is returned then.
fn apply(call: &mut Call, place: &Place, to: &str) -> Result<Option<String>, String> {
    let no_note = |why: &io::Error| {
        let why = trouble(why, &profiles::note_file(place));
        sentence("profile_no_note", &[("why", why)])
    };
    if let Some(_idle) = mode::no_voice(place).map_err(|why| no_note(&why))? {
        let _ = fs::remove_file(profiles::note_file(place));
        return match call.restart() {
            true => Ok(None),
            false => Err(sentence("voice_on_old_settings", &[])),
        };
    }
    profiles::leave_note(place).map_err(|why| no_note(&why))?;
    Ok(Some(sentence(
        "profile_when_idle",
        &[("to", to.to_owned())],
    )))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_number_is_grouped_by_thousands() {
        for (number, shown) in [(0, "0"), (999, "999"), (1000, "1,000"), (49152, "49,152")] {
            assert_eq!(grouped(number), shown);
        }
        assert_eq!(grouped(1_234_567), "1,234,567");
    }
}
