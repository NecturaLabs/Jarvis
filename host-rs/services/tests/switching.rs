//! A switch of modes whose restarted server never answers, with a stand-in for `systemctl` and for the
//! server. `tests/test_ctl_switching.py` has the rest, where such a wait would take a minute.

mod laid_out;

use std::{
    fs::{self, Permissions},
    io::{Read as _, Write as _},
    net::TcpListener,
    os::unix::fs::PermissionsExt as _,
    thread,
    time::Duration,
};

use jarvis_services::{
    Mode, Place,
    lifecycle::Talk,
    mode::{self, By},
    switching::{Asker, Switched, Switcher},
    units,
};
use serde_json::{Map, Value, json};

/// The server runs all the time, and each restart is written down.
const SYSTEMCTL: &str = r#"#!/bin/sh
case "$2" in
is-active) echo active ;;
show) printf 'LoadState=loaded\nActiveState=active\n' ;;
restart | try-restart) echo "$2" >>"${0%/*}/restarts" ;;
*) ;;
esac
"#;

#[derive(Default)]
struct Asks(Vec<String>);

impl Talk for Asks {
    fn line(&mut self, _: &str) {}

    fn warn(&mut self, _: &str) {}
}

impl Asker for Asks {
    fn busy(&mut self) -> bool {
        false
    }

    fn stopped(&self) -> bool {
        false
    }

    fn audit(&mut self, event: &str, _: Map<String, Value>) {
        self.0.push(event.into());
    }
}

fn restarts(home: &str) -> Vec<String> {
    let made = fs::read_to_string(format!("{home}/bin/restarts")).unwrap_or_default();
    made.lines().map(str::to_owned).collect()
}

/// A home in the normal mode, whose server answers after `answers` restarts and no other number.
fn home(home: &str, answers: &'static [usize]) -> Place {
    let cases = include_str!("../../../contracts/cases/lifecycle.json");
    let cases: Value = serde_json::from_str(cases).unwrap();
    laid_out::lay_out(home, &json!({"run": "engine"}), &cases["runs"]);
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let settings = format!(
        "[strata]\nhome = \"{home}/strata-home\"\ncomponents_parent = \"{home}/components\"\n\
         run_config = \"{home}/install/run.json\"\nport = {port}\nmin_free_ram_mib = 0\n\
         [coding]\ncontext = 65536\n"
    );
    laid_out::write(home, "config/jarvis-host/config.toml", &settings.into());
    laid_out::write(
        home,
        "state/jarvis-host/strata.env",
        &"STRATA_API_KEY=made-up\n".into(),
    );
    laid_out::write(home, "bin/systemctl", &SYSTEMCTL.into());
    fs::set_permissions(
        format!("{home}/bin/systemctl"),
        Permissions::from_mode(0o700),
    )
    .unwrap();
    let folder = home.to_owned();
    thread::spawn(move || {
        while let Ok((mut asks, _)) = listener.accept() {
            let _ = asks.read(&mut [0; 4096]);
            if answers.contains(&restarts(&folder).len()) {
                let body = r#"{"data": [{"id": "made-up", "status": {"value": "unloaded"}}]}"#;
                let size = body.len();
                let _ = write!(
                    asks,
                    "HTTP/1.1 200 OK\r\nContent-Length: {size}\r\n\r\n{body}"
                );
            }
        }
    });
    let mut place = laid_out::place(home, false, &Value::Null);
    place.server_wait = Duration::from_millis(300);
    let strata = jarvis_services::Strata::of(&place.settings().unwrap().values, Mode::Normal);
    jarvis_services::write_strata_profile(&strata, &place).unwrap();
    let unit = units::strata_unit(&strata, &place).unwrap();
    units::write(&place, &[(units::STRATA, unit)]).unwrap();
    place
}

fn switch(place: &Place, to: Mode, asks: &mut Asks) -> Switched {
    let values = place.settings().unwrap().values;
    let done = Switcher::new(place, &values, asks).switch(to, By::Owner);
    done.unwrap()
}

/// The server's files, and the mode that is noted beside the saved one.
fn left(place: &Place) -> ([String; 2], Value) {
    let unit = format!("{}/{}", place.unit_folder(), units::STRATA);
    let files = [place.profile_file(), unit].map(|path| fs::read_to_string(path).unwrap());
    let state = fs::read_to_string(format!("{}/mode.json", place.state)).unwrap();
    let state: Value = serde_json::from_str(&state).unwrap();
    (files, state["pending"].clone())
}

#[test]
fn a_server_that_never_answers_gets_its_old_files_back() {
    let folder = tempfile::tempdir().unwrap();
    let path = folder.path().to_str().unwrap();
    let place = home(path, &[0, 2]);
    let mut asks = Asks::default();
    let unit = format!("{}/{}", place.unit_folder(), units::STRATA);
    let before = [place.profile_file(), unit].map(|path| fs::read_to_string(path).unwrap());

    let done = switch(&place, Mode::Coding, &mut asks);

    let why = done.error.unwrap();
    assert!(why.contains("did not come back in coding mode"), "{why}");
    assert!(!why.contains("not confirmed"), "{why}");
    assert_eq!(asks.0, ["mode_switch_failed"]);
    assert_eq!(restarts(path), ["try-restart"; 2]);
    assert_eq!(mode::current(&place), Mode::Normal);
    assert_eq!(left(&place), (before, Value::Null));
}

#[test]
fn one_that_does_not_answer_on_the_old_files_either_is_noted_and_mended_later() {
    let folder = tempfile::tempdir().unwrap();
    let path = folder.path().to_str().unwrap();
    let place = home(path, &[3]);
    let mut asks = Asks::default();

    let done = switch(&place, Mode::Coding, &mut asks);

    let why = done.error.unwrap();
    assert!(why.contains("not confirmed back"), "{why}");
    assert_eq!(mode::current(&place), Mode::Normal);
    assert_eq!(left(&place).1, "coding");

    // The next one who asks for the mode restarts the server for the note alone.
    let done = switch(&place, Mode::Normal, &mut asks);
    assert_eq!((done.error, done.restarted), (None, true));
    assert_eq!(restarts(path).len(), 3);
    assert_eq!(left(&place).1, Value::Null);
}
