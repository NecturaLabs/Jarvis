//! Writes what `jarvisctl` gives the model server, or says it, for the tests of a switch.
//!
//! `served <python> <mode> profile` writes the profile of that mode into the folders of the user
//! that the environment names, `unit` writes the unit, and `show` prints the profile that is due.
//! `voice` prints the unit of the voice service, which is the same in each mode.

use std::{env, error::Error, path::Path};

use jarvis_program::pyjson;
use jarvis_services::{Mode, Place, Refused, Strata, strata_profile, units, write_strata_profile};
use jarvis_settings::folders::Folders;

fn main() -> Result<(), Box<dyn Error>> {
    let given: Vec<_> = env::args().skip(1).collect();
    let [python, mode, what] = &given[..] else {
        return Err("name a Python, a mode and what to do".into());
    };
    let folders = Folders::of_user().ok_or("no home folder")?;
    let place = Place::new(&folders, false, Path::new(python)).ok_or("a path is no text")?;
    let mode = Mode::named(mode).ok_or("no such mode")?;
    let strata = Strata::of(&place.settings()?.values, mode);
    match &**what {
        "profile" => drop(write_strata_profile(&strata, &place).map_err(Refused::from)?),
        "unit" => {
            let unit = units::strata_unit(&strata, &place)?;
            units::write(&place, &[(units::STRATA, unit)]).map_err(Refused::from)?;
        }
        "show" => println!(
            "{}",
            pyjson::indented(&strata_profile(&strata, &place)?.into())
        ),
        "voice" => print!("{}", units::jarvis_unit(&place, false, 0)?),
        _ => return Err("nothing of that name".into()),
    }
    Ok(())
}
