//! What a new version does to the files of the services in its own update.

mod laid_out;

use std::{fs, os::unix::fs::symlink, path::Path};

use jarvis_services::{
    lifecycle::Talk,
    record, renew,
    units::{JARVIS, SPEECH, STRATA},
};
use serde_json::{Value, json};

const CASES: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/cases");
const PROFILE: &str = "config/jarvis-host/strata-profile.json";
const REMOTE: &str = "[strata]\nmode = \"remote\"\nurl = \"http://127.0.0.1:9000\"\n";
const BACKEND: &str = "[strata]\nmode = \"backend\"\n";

#[derive(Default)]
struct Said(String);

impl Talk for Said {
    fn line(&mut self, line: &str) {
        self.0.push_str(&format!("{line}\n"));
    }

    fn warn(&mut self, line: &str) {
        self.0.push_str(&format!("jarvis: {line}\n"));
    }
}

/// Makes the home of an install with these settings, and does something in it.
fn at_home<T>(settings: &str, does: impl FnOnce(&str, &jarvis_services::Place) -> T) -> T {
    let home = tempfile::tempdir().unwrap();
    let home = home.path().to_str().unwrap();
    let cases = fs::read(format!("{CASES}/setup.json")).unwrap();
    let cases: Value = serde_json::from_slice(&cases).unwrap();
    laid_out::lay_out(home, &json!({"run": "engine"}), &cases["runs"]);
    let of_strata = format!(
        "home = \"{home}/strata-home\"\ncomponents_parent = \"{home}/components\"\nrun_config = \"{home}/install/run.json\"\n"
    );
    let settings = match settings {
        REMOTE => settings.to_owned(),
        "" => format!("[strata]\n{of_strata}"),
        backend => format!("{backend}{of_strata}"),
    };
    laid_out::write(home, "config/jarvis-host/config.toml", &settings.into());
    laid_out::write(home, "units/", &"".into());
    laid_out::write(home, "bin/", &"".into());
    symlink(
        format!("{CASES}/systemctl.sh"),
        format!("{home}/bin/systemctl"),
    )
    .unwrap();
    does(home, &laid_out::place(home, false, &Value::Null))
}

#[test]
fn only_the_files_of_what_runs_here_are_written() {
    for (settings, voice, model) in [
        ("", true, true),
        (REMOTE, true, false),
        (BACKEND, false, true),
    ] {
        at_home(settings, |home, place| {
            let mut said = Said::default();
            let values = place.settings().unwrap().values;
            renew::files(place, &mut said, &values).unwrap();
            assert_eq!(said.0, "");
            let is_there = |name: &str| Path::new(home).join(name).is_file();
            let unit = |name: &str| is_there(&format!("config/systemd/user/{name}"));
            assert_eq!((unit(JARVIS), unit(STRATA)), (voice, model), "{settings}");
            assert_eq!(is_there(PROFILE), model, "{settings}");
            // This one is made last, and nothing is told to systemd before that.
            assert!(!unit(SPEECH));
            assert!(!is_there("calls"));
        });
    }
}

#[test]
fn the_process_that_speaks_is_wanted_where_the_voice_is() {
    for (settings, listens, refuses) in [
        ("", true, false),
        ("", true, true),
        (REMOTE, true, false),
        (BACKEND, false, true),
    ] {
        at_home(settings, |home, place| {
            let units = |names: &[&str]| record::Record {
                units: names.iter().map(|name| (*name).to_owned()).collect(),
                ..record::Record::default()
            };
            record::add(place, units(&[JARVIS])).unwrap();
            if refuses {
                laid_out::write(home, &format!("units/{SPEECH}.fails"), &"".into());
            }
            let values = place.settings().unwrap().values;
            let is_well = renew::speech(place, &mut Said::default(), &values);

            assert_eq!(is_well, !(refuses && listens), "{settings}");
            let calls = fs::read_to_string(format!("{home}/calls")).unwrap_or_default();
            let asked = format!("--user enable {SPEECH}\n");
            assert_eq!(calls, if listens { &asked } else { "" });
            let unit = format!("{home}/config/systemd/user/{SPEECH}");
            assert_eq!(Path::new(&unit).is_file(), listens);
            let noted = record::read(place).unwrap().unwrap().units;
            assert_eq!(noted.contains(&SPEECH.to_owned()), listens);
        });
    }
}

#[test]
fn an_install_from_before_the_record_gets_none() {
    at_home("", |_home, place| {
        let values = place.settings().unwrap().values;
        assert!(renew::speech(place, &mut Said::default(), &values));
        assert!(record::read(place).unwrap().is_none());
    });
}
