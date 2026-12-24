//! What the new version does itself of an update: `jarvis-ctl finish <environment> <phase>`.
//!
//! The version before makes the update. It starts the program that is in the checkout by then, for
//! only that knows what it needs. `health` writes the files of the services and sees that they can
//! run, `ready` waits for those that ran before, and `programs` sees that the Rust programs are
//! there. The one that asked shows what is said here when it fails.

use std::{ffi::OsString, path::Path, process::ExitCode, thread, time::Duration};

use jarvis_services::{
    Place, lifecycle::Talk as _, of_updates, renew, runner::Runner, saving::NotSaved, steps::Steps,
    trouble, update,
};
use jarvis_settings::{Settings, folders::Folders, newest};

use crate::{
    change::{Call, Values},
    control, doctor,
    door::{PYTHON, REFUSED},
    lifecycle::audited,
    line::Asked,
    server::Server,
    status,
};

/// How long a service may take to answer after systemd started it.
const ANSWERS: Duration = Duration::from_secs(30);
const AGAIN: Duration = Duration::from_millis(250);
/// How long one question to the voice service may take.
const SAYS: Duration = Duration::from_secs(1);

/// Does the phase that `words` begin with, for the checkout of this environment of Python.
pub fn answer(environment: &Path, words: &[OsString]) -> ExitCode {
    let words: Vec<_> = words.iter().filter_map(|word| word.to_str()).collect();
    let folders = Folders::of_user();
    let place = folders.and_then(|of| Place::new(&of, false, &environment.join(PYTHON)));
    let (Some(place), Some(root)) = (place, environment.parent()) else {
        return jarvis_program::failed("no home folder");
    };
    let mut call = Call::new(&Asked::bare("update"), false, &[], &place);
    let settings = match place.settings() {
        Ok(settings) => settings,
        Err(why) => {
            call.warn(&why.0);
            return ExitCode::FAILURE;
        }
    };
    let code = match &*words {
        ["health"] => health(&mut call, settings),
        ["ready", services @ ..] => ready(&mut call, &settings, services),
        ["programs", how @ ..] => programs(&mut call, root, how.contains(&"--quiet")),
        _ => REFUSED,
    };
    ExitCode::from(code)
}

fn health(call: &mut Call, settings: Settings) -> u8 {
    let place = &call.place.clone();
    let values = &settings.values.clone();
    let python = place.python.clone();
    let started = doctor::Mine::from_now_on();
    let loads = thread::spawn(move || renew::loads(&python));
    if let Err(why) = renew::files(place, call, values) {
        call.warn(&why);
        return 1;
    }
    let mut wrong = doctor::before_a_start(place.clone(), settings);
    // A panic of that thread was told already.
    if let Err(why) = loads.join().unwrap_or_else(|_| Err(String::new())) {
        wrong.push(why);
    }
    drop(started);
    wrong.iter().for_each(|line| call.line(line));
    // Last, so that nothing is told to systemd for a version that does not run.
    u8::from(!wrong.is_empty() || !renew::speech(place, call, values))
}

/// Waits for the services that the update started. Only then is a settings file of an older version
/// written anew: that version could not read it, and there is nothing to go back to any more.
fn ready(call: &mut Call, settings: &Settings, services: &[&str]) -> u8 {
    if services.contains(&"strata")
        && let Err(state) = served(&settings.values, &call.place)
    {
        call.warn(&of_updates("server_not_ready", &[("state", &state)]));
        return 1;
    }
    if services.contains(&"voice") {
        let told = status::waited(ANSWERS, AGAIN, || control::send("status", SAYS));
        if told.is_none_or(|told| told.get("ok") != Some(&true.into())) {
            call.warn(&of_updates("voice_not_ready", &[]));
            return 1;
        }
    }
    if settings.migration.found < newest()
        && let Err(why) = call.place.save(&[])
    {
        let why = match why {
            NotSaved::Refused(why) => why.0,
            NotSaved::File(why) => trouble(&why, &call.place.settings_file()),
        };
        call.warn(&of_updates("settings_stay", &[("why", &why)]));
    }
    0
}

/// Waits until the model server answers, whatever its model is at. The error is its state.
fn served(values: &Values, place: &Place) -> Result<(), String> {
    let server = Server::usual(values, place);
    let is_local = values["strata"]["mode"] == "local";
    let state = status::waited(ANSWERS, AGAIN, || match is_local {
        true => server.state(),
        false => server.look().state(),
    });
    match state {
        Some(state) if state != "failed" => Ok(()),
        state => Err(state.unwrap_or_else(|| "unreachable".into())),
    }
}

fn programs(call: &mut Call, root: &Path, quiet: bool) -> u8 {
    let place = call.place.clone();
    audited(call, |talk, audit| {
        let mut ways = match Runner::new(&place) {
            Ok(ways) => ways,
            Err(why) => {
                talk.warn(&why.to_string());
                return 1;
            }
        };
        let mut steps = Steps {
            place: &place,
            ways: &mut ways,
            talk,
            audit,
            quiet,
        };
        i32::from(!update::has_programs(&mut steps, root))
    })
}
