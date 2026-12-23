//! The part of `jarvisctl update` that keeps the local Strata current (ADR 0032).

use serde_json::{Map, Value};

use crate::{
    Refused,
    apply::Ran,
    checkout::root,
    contract::of_updates,
    mode,
    profile::write_strata_profile,
    steps::{Steps, Trouble},
    strata::{Mode, Strata},
    strataupdate::{Installed, NotUpdated, SERVER_OFF, Updated, Versions, WAITING},
    units::{JARVIS, STRATA},
};

/// Why a newer Strata is not in use.
enum Left {
    /// A request is answered, which puts the whole update off.
    Busy(String),
    /// Nothing was installed, for the test of the new engine would load a model that is off.
    ServerOff,
    NoRoom(String),
    /// It was installed, and a service that ran does not run or answer since.
    NotRunning(String),
    Failed(String),
}

impl From<Trouble> for Left {
    fn from(why: Trouble) -> Self {
        match why {
            Trouble::Busy(why) => Self::Busy(why),
            Trouble::Failed(why) => Self::Failed(why),
        }
    }
}

impl From<NotUpdated> for Left {
    fn from(why: NotUpdated) -> Self {
        match why {
            NotUpdated::NoRoom(why) => Self::NoRoom(why),
            NotUpdated::Failed(why) => Self::Failed(why),
        }
    }
}

/// Says whether the local Strata is behind.
pub fn show(steps: &mut Steps<'_>, settings: &Map<String, Value>) {
    let strata = Strata::of(settings, Mode::Normal);
    let Some(mut here) = Installed::here(&strata, steps.place, &mut *steps.ways) else {
        return;
    };
    match here.check() {
        Err(why) => {
            let why = why.to_string();
            let line = of_updates("strata_not_checked", &[("why", &why)]);
            steps.talk.warn(&line);
        }
        Ok(versions) => {
            let name = match versions.behind() {
                true => "strata_offered",
                false => "strata_is_current",
            };
            let line = of_updates(name, &[("versions", &versions.to_string())]);
            steps.talk.say(&line);
        }
    }
}

/// Installs a newer Strata, and removes the versions nothing uses. A failure is said and noted, and
/// the rest of the update goes on.
///
/// # Errors
///
/// A request is answered.
pub fn bring(steps: &mut Steps<'_>, settings: &Map<String, Value>) -> Result<(), Trouble> {
    let strata = Strata::of(settings, Mode::Normal);
    let brought = match versions(steps, &strata) {
        Ok(None) => return Ok(()),
        Ok(Some(versions)) if !versions.behind() => Ok((versions, Updated::default())),
        Ok(Some(versions)) => install(steps, &strata).map(|done| (versions, done)),
        Err(why) => Err(why),
    };
    let (versions, done) = match brought {
        Ok(brought) => brought,
        Err(Left::Busy(why)) => return Err(Trouble::Busy(why)),
        Err(left) => {
            say_why(steps, left);
            return Ok(());
        }
    };
    let versions = versions.to_string();
    let named = [("versions", &*versions)];
    if done.changed() {
        steps.talk.say(&of_updates("strata_updated", &named));
        steps.note("strata-update", &[("result", "applied"), named[0]]);
    } else {
        steps.say(&of_updates("strata_is_current", &named));
    }
    match remove_old(steps, &strata, &done) {
        Ok(removed) if removed.is_empty() => {}
        Ok(removed) => {
            let names = removed.join(", ");
            let line = of_updates("strata_removed", &[("names", &names)]);
            steps.talk.say(&line);
            let about = [
                ("result".to_owned(), "removed".into()),
                ("removed".to_owned(), removed.into()),
            ];
            (steps.audit)("strata-update", Map::from_iter(about));
        }
        Err(why) => {
            let why = why.to_string();
            let line = of_updates("strata_not_removed", &[("why", &why)]);
            steps.talk.warn(&line);
            let about = [("result", "not removed"), ("error", &*why)];
            steps.note("strata-update", &about);
        }
    }
    Ok(())
}

fn say_why(steps: &mut Steps<'_>, left: Left) {
    let (line, result, why) = match left {
        Left::NotRunning(why) => ("strata_not_running", "not running", why),
        Left::ServerOff => {
            let why = of_updates("strata_until_on", &[]);
            ("strata_waits_off", SERVER_OFF, why)
        }
        Left::NoRoom(why) => ("strata_waits", WAITING, why),
        Left::Failed(why) | Left::Busy(why) => ("strata_not_updated", "failed", why),
    };
    steps.talk.warn(&of_updates(line, &[("why", &why)]));
    steps.note("strata-update", &[("result", result), ("error", &why)]);
}

/// What is installed and what is newer. `None` without a Strata of this computer.
fn versions(steps: &mut Steps<'_>, strata: &Strata) -> Result<Option<Versions>, Left> {
    let here = Installed::here(strata, steps.place, &mut *steps.ways);
    Ok(here.map(|mut here| here.check()).transpose()?)
}

fn remove_old(
    steps: &mut Steps<'_>,
    strata: &Strata,
    done: &Updated,
) -> Result<Vec<String>, Trouble> {
    let here = Installed::here(strata, steps.place, &mut *steps.ways);
    let removed = here.map(|mut here| here.remove_old(&done.unproven, &mut *steps.talk));
    let removed = removed
        .transpose()
        .map_err(|why| Trouble::Failed(why.to_string()))?;
    let removed = removed.unwrap_or_default();
    if !removed.is_empty() {
        write_profile(steps)?;
    }
    Ok(removed)
}

/// Installs the newer Strata while the services are down, and starts again those that ran.
///
/// Whether the model of the test fits in the memory is looked at before anything stops, and again
/// once the services are down.
fn install(steps: &mut Steps<'_>, strata: &Strata) -> Result<Updated, Left> {
    let place = steps.place;
    let home = place.folders.home.clone();
    let checkout = root(place)?;
    let _quiet = mode::quiet(place)?;
    let ran = Ran::now(steps, &home)?;
    if !ran.server {
        return Err(Left::ServerOff);
    }
    room(steps, strata, "strata update")?;
    let done = (|| -> Result<Updated, Left> {
        if ran.voice {
            steps.systemctl(&home, &["stop", JARVIS])?;
        }
        steps.systemctl(&home, &["stop", STRATA])?;
        room(steps, strata, "strata update test start")?;
        let here = Installed::here(strata, place, &mut *steps.ways);
        let done = here.map(|mut here| here.update()).transpose()?;
        let done = done.unwrap_or_default();
        if done.changed() {
            write_profile(steps)?;
        }
        Ok(done)
    })();
    if done.is_err() {
        steps.ways.undisturbed();
    }
    // Each by itself, so that one that fails does not hold the other back.
    let mut started = true;
    for unit in [STRATA, JARVIS] {
        let start = match unit {
            STRATA => steps.systemctl(&home, &["start", STRATA]),
            _ if ran.voice => ran.start_voice(steps, &home),
            _ => continue,
        };
        if let Err(why) = start {
            let about = [("unit", unit), ("why", &*why.to_string())];
            steps.talk.warn(&of_updates("not_started_again", &about));
            started = false;
        }
    }
    let done = done?;
    if !started {
        return Err(Left::NotRunning(of_updates("strata_no_start", &[])));
    }
    match ran.answer(steps, &checkout, false) {
        Ok(()) => Ok(done),
        Err(_) => Err(Left::NotRunning(of_updates("strata_no_answer", &[]))),
    }
}

fn room(steps: &mut Steps<'_>, strata: &Strata, action: &str) -> Result<(), Left> {
    match Installed::here(strata, steps.place, &mut *steps.ways) {
        Some(here) => Ok(here.require_room(action, steps.audit)?),
        None => Ok(()),
    }
}

/// Writes the model server's profile anew, for it names files of the version in use.
fn write_profile(steps: &Steps<'_>) -> Result<(), Trouble> {
    let settings = steps.place.settings()?;
    let strata = Strata::of(&settings.values, mode::current(steps.place));
    write_strata_profile(&strata, steps.place).map_err(Refused::from)?;
    Ok(())
}
