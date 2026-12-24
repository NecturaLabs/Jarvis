//! The cases in `contracts/cases/strata-updates.json`, recorded from Python's `strataupdate.py`:
//! what Strata is asked, what comes of it, what is said and which versions are left.
//!
//! `tests/strata_update_cases.py` puts a case to Python.

mod laid_out;

use std::{
    cell::RefCell,
    collections::BTreeSet,
    fs::{self, Permissions},
    os::unix::fs::PermissionsExt as _,
    path::Path,
    process::{Child, Command},
};

use jarvis_services::{
    Mode, Place, Strata,
    lifecycle::Talk,
    strataupdate::{Installed, NotUpdated, note},
    units,
    ways::{Call, Ended, Ways},
};
use rustix::process::getuid;
use serde_json::{Map, Value, json};

const STRATA: &str = "[strata]\nhome = \"{home}/strata\"\ncomponents_parent = \"{home}/data\"\n";

/// Stands for the `strata` command.
struct Stand<'a> {
    answers: &'a Value,
    calls: Vec<Value>,
    tested: Vec<Value>,
}

impl Ways for Stand<'_> {
    fn run(&mut self, call: &Call<'_>) -> Result<Ended, String> {
        let with: Map<_, _> = call
            .with
            .iter()
            .map(|(name, value)| ((*name).to_owned(), json!(value)))
            .collect();
        self.calls
            .push(json!([call.args, call.within, call.most.as_secs(), with]));
        if let Some(at) = call.args.iter().position(|arg| arg == "--model-config") {
            let test = &call.args[at + 1];
            let mode = fs::metadata(test).unwrap().permissions().mode() & 0o777;
            let data: Value = serde_json::from_slice(&fs::read(test).unwrap()).unwrap();
            self.tested.push(json!([format!("0o{mode:o}"), data]));
        }
        let text = |value: &Value| value.as_str().unwrap().to_owned();
        let ended = |code, out, err| Ok(Ended { code, out, err });
        match self.answers.get(call.args[1..3].join(" ")) {
            None => ended(0, "{\"ok\": true}\n".into(), String::new()),
            Some(Value::String(_)) => Err("strata took too long".into()),
            Some(Value::Array(said)) => {
                let code = said[0].as_i64().unwrap() as i32;
                ended(code, text(&said[1]), text(&said[2]))
            }
            Some(said) => ended(0, format!("a line\n{said}\n"), String::new()),
        }
    }
}

#[derive(Default)]
struct Said(Vec<String>);

impl Talk for Said {
    fn line(&mut self, line: &str) {
        panic!("nothing is said but what went wrong: {line}");
    }

    fn warn(&mut self, line: &str) {
        self.0.push(format!("jarvis: {line}"));
    }
}

/// Stops the program that works in a folder.
struct Works(Child);

impl Drop for Works {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn left(home: &Path, folder: &Path, found: &mut Vec<String>) {
    for entry in fs::read_dir(folder).into_iter().flatten() {
        let path = entry.unwrap().path();
        let name = path.strip_prefix(home).unwrap().to_str().unwrap();
        if path.is_symlink() {
            found.push(format!("{name}@"));
        } else if path.is_dir() {
            found.push(format!("{name}/"));
            left(home, &path, found);
        } else {
            found.push(name.to_owned());
        }
    }
}

fn lay_out(home: &str, case: &Value) -> Place {
    laid_out::lay_out(home, case, &Value::Null);
    let free = case["free_kib"].as_u64().unwrap_or(64 << 20);
    laid_out::write(
        home,
        "meminfo",
        &format!("MemAvailable: {free} kB\n").into(),
    );
    let user = getuid().as_raw();
    let slice = format!("user.slice/user-{user}.slice/user@{user}.service");
    let stat = format!("cgroup/{slice}/{}/memory.stat", units::STRATA);
    let held = case["held"].as_u64().unwrap_or(0);
    laid_out::write(home, &stat, &format!("anon {held}\n").into());
    let settings = format!("{STRATA}{}", case["settings"].as_str().unwrap_or_default());
    laid_out::write(home, "config/jarvis-host/config.toml", &settings.into());
    let mut place = laid_out::place(home, false, case);
    place.meminfo = format!("{home}/meminfo").into();
    place.cgroups = format!("{home}/cgroup").into();
    place
}

fn step(
    (strata, place, last, is_off): (&Strata, &Place, &str, bool),
    stand: &mut Stand<'_>,
    (said, audited): (&mut Said, &RefCell<Vec<Value>>),
    step: &[&str],
) -> Value {
    let here = Installed::here(strata, place, stand);
    let done = match (step, here) {
        (["here"], here) => Ok(json!(here.is_some())),
        (["note"], None) => Ok(json!([])),
        (step, None) => panic!("{step:?} without Strata"),
        (["check"], Some(mut here)) => here
            .check()
            .map(|versions| json!([versions.to_string(), versions.behind()])),
        (["note"], Some(mut here)) => Ok(json!([note(here.check(), last, is_off)])),
        (["update"], Some(mut here)) => here
            .update()
            .map(|done| json!([done.engine, done.control, done.unproven, done.changed()])),
        (["remove", new @ ..], Some(mut here)) => {
            let new: BTreeSet<_> = new.iter().map(|name| (*name).to_owned()).collect();
            here.remove_old(&new, said).map(|removed| json!(removed))
        }
        (["room", action], Some(here)) => {
            let audit = |event: &str, about: Map<String, Value>| {
                let mut line = Map::from_iter([("event".to_owned(), event.into())]);
                line.extend(about);
                audited.borrow_mut().push(line.into());
            };
            here.require_room(action, &audit).map(|()| Value::Null)
        }
        (step, _) => panic!("{step:?}"),
    };
    done.unwrap_or_else(|why| match why {
        NotUpdated::NoRoom(why) => json!({"no room": why}),
        NotUpdated::Failed(why) => json!({"failed": why}),
    })
}

fn answer(home: &str, case: &Value) -> Value {
    let place = lay_out(home, case);
    let strata = Strata::of(&place.settings().unwrap().values, Mode::Normal);
    let answers = case["answers"].to_string().replace("{home}", home);
    let answers: Value = serde_json::from_str(&answers).unwrap();
    let mut stand = Stand {
        answers: &answers,
        calls: Vec::new(),
        tested: Vec::new(),
    };
    let folders = |key: &str| {
        let folders = case[key].as_array().cloned().unwrap_or_default();
        let folders = folders.into_iter();
        folders.map(|name| format!("{home}/{}", name.as_str().unwrap()))
    };
    let works: Vec<_> = folders("works_in")
        .map(|folder| {
            let mut sleep = Command::new("/usr/bin/sleep");
            Works(sleep.arg("60").current_dir(folder).spawn().unwrap())
        })
        .collect();
    let shut = |mode: u32| {
        for folder in folders("shut") {
            fs::set_permissions(folder, Permissions::from_mode(mode)).unwrap();
        }
    };
    let (mut said, audited) = (Said::default(), RefCell::default());
    shut(0);
    let mut answers = Vec::new();
    for asked in case["does"].as_array().unwrap() {
        let asked = asked.as_array().unwrap().iter();
        let asked: Vec<_> = asked.map(|word| word.as_str().unwrap()).collect();
        let last = case["last"].as_str().unwrap_or_default();
        let on = (&strata, &place, last, case["off"] == true);
        answers.push(step(on, &mut stand, (&mut said, &audited), &asked));
    }
    shut(0o700);
    drop(works);
    let unproven = fs::read(format!("{home}/state/jarvis-host/strata-unproven.json")).ok();
    let unproven: Value =
        unproven.map_or(Value::Null, |text| serde_json::from_slice(&text).unwrap());
    let mut found = Vec::new();
    for folder in ["data", "state"] {
        left(Path::new(home), &Path::new(home).join(folder), &mut found);
    }
    if case["last"].is_string() || !audited.borrow().is_empty() {
        found.push("state/jarvis-host/".into()); // where Python keeps its audit log
    }
    found.sort();
    let answer = json!({"answers": answers, "calls": stand.calls, "tested": stand.tested,
        "warned": said.0, "audited": audited.into_inner(), "unproven": unproven, "left": found});
    serde_json::from_str(&answer.to_string().replace(home, "{home}")).unwrap()
}

#[test]
fn strata_is_kept_current_as_recorded() {
    let cases = include_str!("../../../contracts/cases/strata-updates.json");
    let cases: Value = serde_json::from_str(cases).unwrap();
    let mut wrong = Vec::new();
    for case in cases["cases"].as_array().unwrap() {
        let home = tempfile::tempdir().unwrap();
        let got = answer(home.path().to_str().unwrap(), case);
        for (what, given) in case["gives"].as_object().unwrap() {
            if got[what] != *given {
                let (about, got) = (&case["about"], &got[what]);
                wrong.push(format!("{about}: {what}\n{got}\nnot\n{given}"));
            }
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n\n"));
}
