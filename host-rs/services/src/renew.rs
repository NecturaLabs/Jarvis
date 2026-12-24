//! What the new version does to the services in its own update: it writes their files and sees that
//! their code loads (`jarvis-ctl finish`).
//!
//! The one that makes the update holds the lock of the modes, so none is taken here.

use std::{process::Command, time::Duration};

use jarvis_system::ran::Ran;
use serde_json::{Map, Value};

use crate::{
    NotWritten,
    contract::{UPDATES, of_updates, said},
    lifecycle::Talk,
    place::Place,
    profile::write_strata_profile,
    python::trouble,
    record::{self, Record},
    setup::{pinned, speech_unit, write_profiles},
    strata::{Mode, Role, Strata},
    units::{self, JARVIS, STRATA},
};

/// How long the code of the services may take to load, from a cold drive too. All of `health` has
/// a minute.
const LOADS: Duration = Duration::from_secs(50);

/// Writes the units, and the profile of the model server, as this version makes them. Where only a
/// part of Jarvis runs, the files of the others are not made.
///
/// # Errors
///
/// Why one of them cannot be written.
pub fn files(
    place: &Place,
    talk: &mut dyn Talk,
    values: &Map<String, Value>,
) -> Result<(), String> {
    written(place, talk, values).map_err(|why| match why {
        NotWritten::Refused(why) | NotWritten::File(why) => why.0,
    })
}

fn written(
    place: &Place,
    talk: &mut dyn Talk,
    values: &Map<String, Value>,
) -> Result<(), NotWritten> {
    let strata = Strata::of(values, Mode::Normal);
    let texts = match strata.mode {
        Role::Remote => vec![(JARVIS, units::jarvis_unit(place, true, 0)?)],
        Role::Backend => {
            write_strata_profile(&strata, place)?;
            vec![(STRATA, units::strata_unit(&strata, place)?)]
        }
        Role::Local => {
            let (served, _) = write_profiles(place, talk, values)?;
            let voice = units::jarvis_unit(place, false, pinned(values, place))?;
            vec![
                (STRATA, units::strata_unit(&served, place)?),
                (JARVIS, voice),
            ]
        }
    };
    units::write(place, &texts).map(drop)
}

/// Has the voice service and Jarvis Web bring up the process that speaks, which starts nothing. An
/// install of a version that had none gets it so. Says why when that fails, and returns whether it
/// went well.
pub fn speech(place: &Place, talk: &mut dyn Talk, values: &Map<String, Value>) -> bool {
    let role = Strata::of(values, Mode::Normal).mode;
    let (unit, code) = match speech_unit(place, talk, role) {
        Ok(made) => made,
        Err(NotWritten::Refused(why) | NotWritten::File(why)) => {
            talk.warn(&why.0);
            return false;
        }
    };
    // An install from before there was a record has none to add to.
    let noted = match record::read(place) {
        Ok(None) => Ok(()),
        Ok(Some(_)) => {
            let made = Record {
                units: Vec::from_iter(unit.map(|_| units::SPEECH.to_owned())),
                ..Record::default()
            };
            record::add(place, made).map_err(|why| trouble(&why, &record::file(place)))
        }
        Err(why) => Err(why.0),
    };
    if let Err(why) = noted {
        talk.warn(&said("record_unwritten", &[("why", why)]));
    }
    code == 0
}

/// Loads the code of the services that are still Python, or returns what Python says of it. One that
/// is stopped would load its own only at its next start, long after the update.
///
/// # Errors
///
/// It does not load.
pub fn loads(python: &str) -> Result<(), String> {
    let mut command = Command::new(python);
    let ran = Ran::of(command.args(["-P", "-c", &UPDATES.own.loads]), LOADS);
    let ran = ran.map_err(|why| trouble(&why, python))?;
    match ran.succeeded() {
        true => Ok(()),
        false => {
            let said = String::from_utf8_lossy(&ran.err);
            Err(of_updates("not_loaded", &[("why", said.trim_end())]))
        }
    }
}
