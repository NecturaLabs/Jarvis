//! The cases in `contracts/cases/lifecycle.json`, recorded from Python's `cli/lifecycle.py`: every
//! call of `systemctl`, every line, the exit code and the files that are there afterwards.

mod held;
mod laid_out;

use std::{
    cell::{Cell, RefCell},
    fs,
    path::Path,
    sync::{Arc, atomic::AtomicBool},
    time::Duration,
};

use jarvis_services::{
    Place, Strata,
    lifecycle::{Lifecycle, Talk, Waiting, restart_running_voice},
    mode, units, write_strata_profile,
};
use rustix::{
    fs::{FlockOperation, flock},
    process::getuid,
};
use serde_json::{Map, Value, json};

const STAND_IN: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../contracts/cases/systemctl.sh"
);

#[derive(Default)]
struct Said {
    out: String,
    err: String,
}

impl Talk for Said {
    fn line(&mut self, line: &str) {
        self.out.push_str(&format!("{line}\n"));
    }

    fn warn(&mut self, line: &str) {
        self.err.push_str(&format!("jarvis: {line}\n"));
    }
}

/// The files in Jarvis's folders, as they are named from `home`.
fn names(home: &Path, folder: &Path, found: &mut Vec<String>) {
    for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
        if entry.file_type().unwrap().is_dir() {
            names(home, &entry.path(), found);
        } else {
            let path = entry.path();
            let name = path.strip_prefix(home).unwrap();
            found.push(name.to_str().unwrap().to_owned());
        }
    }
}

/// Writes what an earlier restart wrote.
fn serve(place: &Place) {
    let settings = place.settings().unwrap();
    let strata = Strata::of(&settings.values, mode::current(place));
    write_strata_profile(&strata, place).unwrap();
    let text = units::strata_unit(&strata, place).unwrap();
    units::write(place, &[(units::STRATA, text)]).unwrap();
}

fn answer(home: &str, case: &Value, runs: &Value) -> Value {
    let write = |name: &str, holds: &str| laid_out::write(home, name, &holds.into());
    laid_out::lay_out(home, case, runs);
    write(
        "config/jarvis-host/config.toml",
        case["settings"].as_str().unwrap(),
    );
    for (unit, state) in case["units"].as_object().into_iter().flatten() {
        write(
            &format!("units/{unit}"),
            &format!("{}\n", state.as_str().unwrap()),
        );
    }
    write("units/", "");
    write("bin/", "");
    fs::copy(STAND_IN, format!("{home}/bin/systemctl")).unwrap();
    let free = case["free_kib"].as_u64().unwrap_or(64 << 20);
    write(
        "meminfo",
        &format!("MemTotal: 1 kB\nMemAvailable: {free} kB\n"),
    );
    let user = getuid().as_raw();
    let slice = format!("user.slice/user-{user}.slice/user@{user}.service/background.slice");
    let held = case["held"].as_u64().unwrap_or(0);
    let stat = format!("cgroup/{slice}/{}/memory.stat", units::STRATA);
    write(&stat, &format!("file 5\nanon {held}\n"));

    let mut place = laid_out::place(home, case["sandbox"] == true, case);
    place.meminfo = format!("{home}/meminfo").into();
    place.cgroups = format!("{home}/cgroup").into();
    if case["served"] == true {
        serve(&place);
    }
    let _request = (case["answering"] == true).then(|| {
        write("state/jarvis-host/mode-answering.lock", "");
        let file = fs::File::open(format!("{home}/state/jarvis-host/mode-answering.lock"));
        let file = file.unwrap();
        flock(&file, FlockOperation::LockShared).unwrap();
        file
    });

    let mut said = Said::default();
    let audited = RefCell::new(Vec::new());
    let audit = |event: &str, about: Map<String, Value>| {
        let mut line = Map::from_iter([("event".to_owned(), event.into())]);
        line.extend(about);
        audited.borrow_mut().push(Value::Object(line));
    };
    let mut lifecycle = Lifecycle::new(&place, &mut said, &audit);
    let _held = held::by_others(home, case);
    let code = match case["command"].as_str().unwrap() {
        "start" => lifecycle.start(),
        "stop" => lifecycle.stop(),
        "restart" => lifecycle.restart(),
        command => panic!("no such command: {command}"),
    };
    let calls = fs::read_to_string(format!("{home}/calls")).unwrap_or_default();
    let mut files = Vec::new();
    for folder in ["config", "state"] {
        names(Path::new(home), &Path::new(home).join(folder), &mut files);
    }
    let audited = audited.into_inner();
    if !audited.is_empty() {
        files.push("state/jarvis-host/audit.jsonl".into()); // kept by the test here
    }
    files.sort();
    let answer = json!({
        "code": code,
        "out": said.out,
        "err": said.err,
        "calls": calls.lines().collect::<Vec<_>>(),
        "audited": audited,
        "files": files,
    });
    serde_json::from_str(&answer.to_string().replace(home, "{home}")).unwrap()
}

#[test]
fn every_command_does_what_python_does() {
    let cases = include_str!("../../../contracts/cases/lifecycle.json");
    let cases: Value = serde_json::from_str(cases).unwrap();
    let mut wrong = Vec::new();
    for case in cases["cases"].as_array().unwrap() {
        let home = tempfile::tempdir().unwrap();
        let got = answer(home.path().to_str().unwrap(), case, &cases["runs"]);
        for (what, asked) in case["does"].as_object().unwrap() {
            if got[what] != *asked {
                let (command, about) = (&case["command"], &case["about"]);
                wrong.push(format!(
                    "{command}, {about}: {what}\n{}\nnot\n{asked}",
                    got[what]
                ));
            }
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n\n"));
}

/// Starts Jarvis with a wait on a terminal, and returns what it said and how often it asked
/// whether the model is loaded.
fn waited(loaded: impl Fn(u32) -> bool, interrupted: bool, skips: bool) -> (Said, u32) {
    let home = tempfile::tempdir().unwrap();
    let home = home.path().to_str().unwrap();
    for folder in ["units/", "bin/"] {
        laid_out::write(home, folder, &"".into());
    }
    if skips {
        laid_out::write(home, "units/jarvis.service.skips", &"".into());
    }
    fs::copy(STAND_IN, format!("{home}/bin/systemctl")).unwrap();
    let place = laid_out::place(home, false, &Value::Null);
    let asked = Cell::new(0);
    let ask = |_: &Strata| {
        asked.set(asked.get() + 1);
        loaded(asked.get())
    };
    let waiting = Waiting {
        loaded: &ask,
        screen: Box::new(std::io::sink()),
        interrupted: Arc::new(AtomicBool::new(interrupted)),
        most: Duration::from_millis(300),
        pause: Duration::from_millis(20),
    };
    let mut said = Said::default();
    let audit = |_: &str, _: Map<String, Value>| {};
    let mut lifecycle = Lifecycle::new(&place, &mut said, &audit).waiting(waiting);
    assert_eq!(lifecycle.start(), 0);
    (said, asked.get())
}

#[test]
fn a_start_on_a_terminal_waits_for_the_model() {
    let both = "jarvis: active, model server: active\n";
    let (said, asked) = waited(|times| times == 3, false, false);
    assert_eq!((said.out.as_str(), asked), (both, 3));

    let (said, _) = waited(|_| false, false, false);
    let slow = "jarvis: the model is still loading; jarvisctl status says when it is ready\n";
    assert_eq!(said.out, format!("{slow}{both}"));

    let (said, asked) = waited(|_| false, true, false);
    let left = "jarvis: stopped waiting; the model goes on loading in the background\n";
    assert_eq!((said.out, asked), (format!("{left}{both}"), 0));

    // Without the voice service nobody asks for the model, so there is nothing to wait for.
    let (said, asked) = waited(|_| false, false, true);
    let stopped = "jarvis: inactive, model server: active\n";
    assert_eq!((said.out.as_str(), asked), (stopped, 0));
}

#[test]
fn a_changed_setting_restarts_a_running_voice_and_never_the_model() {
    let restarted = |state: &str, fails: bool, wait: bool| {
        let home = tempfile::tempdir().unwrap();
        let home = home.path().to_str().unwrap();
        laid_out::write(home, "units/jarvis.service", &format!("{state}\n").into());
        laid_out::write(home, "bin/", &"".into());
        if fails {
            laid_out::write(home, "units/try-restart.fails", &"".into());
        }
        fs::copy(STAND_IN, format!("{home}/bin/systemctl")).unwrap();
        let place = laid_out::place(home, false, &Value::Null);
        let mut said = Said::default();
        let done = restart_running_voice(&place, &mut said, wait);
        let calls = fs::read_to_string(format!("{home}/calls")).unwrap();
        (done, said.err, calls)
    };
    let asked = "--user is-active jarvis.service\n";
    let restart = "--user reset-failed jarvis.service\n\
                   --user try-restart jarvis.service --job-mode=ignore-requirements";
    for state in ["inactive", "failed"] {
        let left = (true, String::new(), asked.to_owned());
        assert_eq!(restarted(state, false, true), left);
    }
    let (done, said, calls) = restarted("active", false, true);
    assert_eq!((done, said), (true, String::new()));
    assert_eq!(calls, format!("{asked}{restart}\n"));
    let (_, _, calls) = restarted("active", false, false);
    assert_eq!(calls, format!("{asked}{restart} --no-block\n"));
    let (done, said, _) = restarted("active", true, true);
    assert!(!done && said.contains("still runs on the old settings"));
}
