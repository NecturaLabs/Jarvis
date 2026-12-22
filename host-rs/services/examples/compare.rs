//! Holds the units and the profile of an installed Jarvis against what this crate would write.
//!
//! It only reads. For each file it says `same`, or which settings differ, never what they hold.
//! Its one argument is the Python of the checkout that Jarvis runs from:
//!
//! ~~~sh
//! cargo run -p jarvis-services --example compare -- <checkout>/.venv/bin/python
//! ~~~

use std::{collections::BTreeSet, env, error::Error, fs, path::Path, process::Command};

use jarvis_program::pyjson;
use jarvis_services::{Place, Role, Strata, mode, strata_profile, units};
use jarvis_settings::folders::Folders;
use serde_json::Value;

/// What only Python can say so far: how many processors it counts, and how much of a speech model
/// the voice service holds in memory.
const ASK: &str = "\
import os
from jarvis import config, paths, profiles
paths.select_app(paths.HOST_APP)
profiles.start_process()
from jarvis_host.cli.common import pinned_bytes
print(os.cpu_count(), pinned_bytes(config.load().audio), paths.profile())
";

fn main() -> Result<(), Box<dyn Error>> {
    let python = env::args()
        .nth(1)
        .ok_or("name the Python of the checkout")?;
    let said = Command::new(&python).args(["-I", "-c", ASK]).output()?;
    let said = String::from_utf8(said.stdout)?;
    let words: Vec<_> = said.split_whitespace().collect();
    let [processors, pinned, profile] = words[..] else {
        return Err("Python did not answer".into());
    };
    let folders = Folders::of_user().ok_or("no home folder")?;
    let place = Place::new(&folders, profile == "sandbox", Path::new(&python));
    let place = place.ok_or("a folder's name is no text")?;
    let counted = place.processors.to_string();
    say(
        "processors",
        (counted != processors).then(|| "the count".into()),
    );

    let settings = place.settings()?;
    let strata = Strata::of(&settings.values, mode::current(&place));
    if strata.mode != Role::Remote {
        let ours = strata_profile(&strata, &place)?;
        let text = pyjson::indented(&ours.clone().into()) + "\n";
        let installed = fs::read_to_string(place.profile_file())?;
        let theirs: Value = serde_json::from_str(&installed)?;
        let theirs = theirs.as_object().cloned().unwrap_or_default();
        let names: BTreeSet<_> = ours.keys().chain(theirs.keys()).collect();
        let other = names
            .into_iter()
            .filter(|name| ours.get(*name) != theirs.get(*name));
        report(
            "strata-profile.json",
            &text,
            &installed,
            other.cloned().collect(),
        );
        compare(&place, units::STRATA, &units::strata_unit(&strata, &place)?)?;
    }
    let remote = strata.mode == Role::Remote;
    if strata.mode != Role::Backend {
        let voice = units::jarvis_unit(&place, remote, pinned.parse()?)?;
        compare(&place, units::JARVIS, &voice)?;
    }
    if settings.values["audio"]["speech_process"] == true {
        compare(&place, units::SPEECH, &units::speech_unit(&place)?)?;
    }
    Ok(())
}

fn compare(place: &Place, name: &str, ours: &str) -> Result<(), Box<dyn Error>> {
    let installed = fs::read_to_string(format!("{}/{name}", place.unit_folder()))?;
    let [own, theirs] = [ours, &installed].map(|text| text.lines().collect::<BTreeSet<_>>());
    // Only what stands before the `=`, and none of a line that has no such name.
    let name_of = |line: &&str| match line.split_once('=') {
        Some((name, _)) if name.bytes().all(|byte| byte.is_ascii_alphabetic()) => name.to_owned(),
        _ => "a line without a name".to_owned(),
    };
    let other: BTreeSet<_> = own.symmetric_difference(&theirs).map(name_of).collect();
    report(name, ours, &installed, other.into_iter().collect());
    Ok(())
}

fn report(file: &str, ours: &str, installed: &str, other: Vec<String>) {
    let differs = (ours != installed).then(|| match other.is_empty() {
        true => "the order or the white space".into(),
        false => other.join(", "),
    });
    say(file, differs);
}

fn say(what: &str, differs: Option<String>) {
    match differs {
        Some(names) => println!("{what}: differs in {names}"),
        None => println!("{what}: same"),
    }
}
