//! `set_owner_details`: who the user is (`jarvis_host/owner.py`), in the section `[owner]` of their own
//! settings file.
//!
//! Only the details given change. Everything else in the file stays as the user wrote it, and what
//! another program saves at the same moment stays too (`Place::save_what`).

use std::path::Path;

use jarvis_services::{Place, saving::NotSaved};
use jarvis_settings::{Refused, folders::Folders, parse, write::changed};
use jarvis_system::scope::Stop;
use serde_json::{Map, Value};

use crate::{
    Done, Failed, Told, facts,
    request::{Facts, Whose},
    told,
};

pub const NAME: &str = "set_owner_details";
const SECTION: &str = "owner";
const FIELDS: [[&str; 2]; 4] = [
    [SECTION, "name"],
    [SECTION, "pronouns"],
    [SECTION, "birthday"],
    [SECTION, "about"],
];
const FILE: &str = "config.toml";

fn say(name: &str, with: &[(&str, &str)]) -> String {
    facts::details().say(name, with)
}

/// Changes the details that `args` give, in the settings file `path`.
pub fn call(
    path: &Path,
    args: &Map<String, Value>,
    facts: Option<Facts>,
    whose: Whose,
    stop: &Stop,
) -> Done {
    let person = [("person", whose.person())];
    if !facts.is_some_and(Facts::is_own) {
        return Err(Failed::refused(facts::details().refused(&person)));
    }
    let given: Vec<_> = FIELDS
        .iter()
        .filter_map(|way| Some((&way[..], args.get(way[1])?.clone())))
        .collect();
    if given.is_empty() {
        return told(Told::not_done(say("nothing", &[])));
    }
    let not_saved = || Failed::new(say("not_saved", &person));
    let folders = Folders::of_user().ok_or_else(not_saved)?;
    let place = place(path, &folders).ok_or_else(not_saved)?;
    if place.settings().is_err() {
        let name = match whose {
            Whose::Owner => "not_valid",
            Whose::Account => "not_valid_web",
        };
        return Err(Failed::new(say(name, &[])));
    }
    let Ok(given) = as_kept(&given, &folders) else {
        return told(Told::not_done(say("not_one_line", &[])));
    };
    let mut is_late = false;
    let saved = place.save_what(|_| {
        is_late = stop.is_set();
        Ok((!is_late).then(|| given.clone()))
    });
    match saved {
        Ok(_) if is_late => return Err(Failed::stopped()),
        Ok(_) => {}
        // Neither says more to the model: what is wrong may name a file.
        Err(NotSaved::Refused(_) | NotSaved::File(_)) => return Err(not_saved()),
    }
    let done: Vec<_> = given
        .iter()
        .map(|(way, value)| match value.as_str().unwrap_or_default() {
            "" => say("cleared", &[("field", way[1])]),
            value => say("set", &[("field", way[1]), ("value", value)]),
        })
        .collect();
    let about = [person[0], ("done", &*done.join("; "))];
    told(Told::done(say("done", &about)))
}

/// The place whose settings file is `path`. Nothing but that file is used of it.
fn place(path: &Path, folders: &Folders) -> Option<Place> {
    let folder = path.parent().filter(|_| path.ends_with(FILE))?;
    let mut place = Place::new(folders, false, Path::new("/"))?;
    place.config = folder.to_str()?.to_owned();
    Some(place)
}

type Given = Vec<(&'static [&'static str], Value)>;

/// The details as the settings hold them, each on one line. Their own rules say which cannot be.
fn as_kept(given: &Given, folders: &Folders) -> Result<Given, Refused> {
    let settings = parse(&changed("", given, folders)?, folders)?;
    let kept = |&(way, _): &(&'static [&'static str], Value)| {
        (way, settings.values[SECTION][way[1]].clone())
    };
    Ok(given.iter().map(kept).collect())
}
