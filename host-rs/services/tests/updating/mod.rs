//! Puts an update to a home with a real checkout, and says what came of it.

use std::{
    cell::RefCell,
    collections::BTreeMap,
    env, fs,
    os::unix::fs::{PermissionsExt as _, symlink},
    path::{Path, PathBuf},
    process::Command,
};

use jarvis_services::{
    lifecycle::Talk,
    runner::Runner,
    steps::Steps,
    units::{JARVIS, STRATA},
    update::{Asked, Last, notes, run},
};
use serde_json::{Map, Value, json};

use crate::{held, laid_out};

#[path = "../../../../cli-rs/tests/program/mod.rs"]
pub mod program;

const CASES: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/cases");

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

    fn trouble(&mut self, text: &str) {
        self.err.push_str(&format!("{text}\n"));
    }
}

/// Where Git is on this computer.
fn git() -> PathBuf {
    let folders = env::var_os("PATH").unwrap();
    let mut found = env::split_paths(&folders).map(|folder| folder.join("git"));
    found.find(|path| path.is_file()).unwrap()
}

/// Puts one of the stand-ins beside the cases at this place in a home.
pub fn script(home: &str, name: &str, script: &str) {
    let text = fs::read_to_string(format!("{CASES}/{script}")).unwrap();
    let text = text.replace("{home}", home);
    let path = Path::new(home).join(name);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    program::write(&path, text.as_bytes(), "755");
}

/// Makes the home of a case, with its checkout and its services.
pub fn lay_out(home: &str, case: &Value, runs: &Value) {
    let write = |name: &str, holds: &str| laid_out::write(home, name, &holds.into());
    laid_out::lay_out(home, case, runs);
    let settings = case["settings"].as_str().unwrap_or_default();
    let settings = format!("[update]\nbranch = \"main\"\n{settings}");
    write("config/jarvis-host/config.toml", &settings);
    write("units/", "");
    write("calls", "");
    for (unit, state) in case["units"].as_object().into_iter().flatten() {
        write(
            &format!("units/{unit}"),
            &format!("{}\n", state.as_str().unwrap()),
        );
        write(&format!("config/systemd/user/{unit}"), "[Unit]\n");
    }
    write(&format!("units/{JARVIS}.wants"), &format!("{STRATA}\n"));
    let free = case["free_kib"].as_u64().unwrap_or(64 << 20);
    write(
        "meminfo",
        &format!("MemTotal: 1 kB\nMemAvailable: {free} kB\n"),
    );
    script(home, "bin/systemctl", "systemctl.sh");
    script(home, "bin/uv", "updated.sh");
    script(
        home,
        "jarvis/host-rs/target/release/jarvis-ctl",
        "updated.sh",
    );
    script(home, "strata-home/terminal/current/bin/strata", "strata.sh");
    symlink(git(), format!("{home}/bin/git")).unwrap();
    for (call, does) in case["at"].as_object().into_iter().flatten() {
        write(
            &format!("at/{}", call.replace(' ', "_")),
            does.as_str().unwrap(),
        );
    }
    write("begin", case["begin"].as_str().unwrap_or_default());
    let made = Command::new("/bin/sh")
        .args([&format!("{CASES}/checkout.sh"), home])
        .status();
    assert!(made.unwrap().success());
    if let Some(gone) = case["without"].as_str() {
        fs::remove_file(Path::new(home).join(gone)).unwrap();
    }
}

/// The files of the services with their rights, and which units run.
fn left(home: &str) -> BTreeMap<String, String> {
    let mut found = BTreeMap::new();
    let files = |folder: &str| {
        let files = fs::read_dir(Path::new(home).join(folder)).into_iter();
        let files = files.flatten().map(|file| file.unwrap());
        let files = files.filter(|file| file.file_type().unwrap().is_file());
        files
            .map(|file| (file.file_name().into_string().unwrap(), file.path()))
            .collect::<Vec<_>>()
    };
    for folder in ["config/systemd/user", "config/jarvis-host"] {
        for (name, path) in files(folder) {
            if !["config.toml", ".config.toml.lock"].contains(&&*name) {
                let rights = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
                let text = fs::read_to_string(path).unwrap();
                found.insert(format!("{folder}/{name}"), format!("{rights:o} {text}"));
            }
        }
    }
    for (name, path) in files("units") {
        if name.ends_with(".service") {
            let state = fs::read_to_string(path).unwrap();
            found.insert(name, state.trim().to_owned());
        }
    }
    found
}

fn head(home: &str) -> String {
    let mut command = Command::new(git());
    command.args(["rev-parse", "HEAD"]);
    command.current_dir(format!("{home}/jarvis"));
    for name in ["GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"] {
        command.env_remove(name);
    }
    let done = command.output().unwrap();
    let head = String::from_utf8(done.stdout).unwrap();
    match done.status.success() {
        true => head[..12].to_owned(),
        false => String::new(), // one case has no checkout
    }
}

/// The newest event of this name in the audit log a case begins with.
fn last(home: &str, event: &str) -> Option<Last> {
    let log = fs::read_to_string(format!("{home}/state/jarvis-host/audit.jsonl")).ok()?;
    let lines = log.lines().rev();
    let mut lines = lines.map(|line| serde_json::from_str::<Value>(line).unwrap());
    let found = lines.find(|line| line["event"] == event)?;
    Some(Last {
        result: found["result"].as_str()?.to_owned(),
        at: found["ts"].as_str()?.to_owned(),
    })
}

/// The units that an uninstall removes, by the record of the install.
fn record(home: &str) -> Value {
    match fs::read_to_string(format!("{home}/state/jarvis-host/installed.json")) {
        Ok(text) => serde_json::from_str::<Value>(&text).unwrap()["units"].clone(),
        Err(_) => json!([]), // a case has a folder there
    }
}

/// Does something with the steps of an update in the home of a case. Returns what came of it, and what
/// was said and noted.
pub fn with_steps<T>(
    home: &str,
    quiet: bool,
    does: impl FnOnce(&mut Steps<'_>) -> T,
) -> (T, Value) {
    let mut place = laid_out::place(home, false, &Value::Null);
    place.meminfo = format!("{home}/meminfo").into();
    place.cgroups = format!("{home}/cgroup").into();
    let mut said = Said::default();
    let audited = RefCell::new(Vec::new());
    let audit = |event: &str, about: Map<String, Value>| {
        let mut line = Map::from_iter([("event".to_owned(), event.into())]);
        line.extend(about);
        audited.borrow_mut().push(Value::Object(line));
    };
    let mut runner = Runner::new(&place).unwrap();
    let mut steps = Steps {
        place: &place,
        ways: &mut runner,
        talk: &mut said,
        audit: &audit,
        quiet,
    };
    let done = does(&mut steps);
    let told = json!({"out": said.out, "err": said.err, "audited": audited.into_inner()});
    (done, told)
}

/// Makes the update of a case in its home.
pub fn go(home: &str, case: &Value) -> Value {
    let asked = |word: &str| case["asked"].as_array().unwrap().contains(&word.into());
    let by_timer = asked("timer");
    let what = Asked {
        auto: [("on", true), ("off", false)]
            .into_iter()
            .find_map(|(word, on)| asked(word).then_some(on)),
        apply: asked("apply"),
        by_timer,
        uv: by_timer.then(|| format!("{home}/bin/uv")),
    };
    let held = held::by_others(home, case);
    let (code, mut answer) = with_steps(home, asked("quiet"), |steps| match asked("doctor") {
        false => run(steps, &what),
        true => {
            let last = |event| last(home, event);
            let (jarvis, strata) = (last("update"), last("strata-update"));
            let lines = notes(steps, jarvis.as_ref(), strata.as_ref()).unwrap();
            lines.iter().for_each(|line| steps.talk.line(line));
            0
        }
    });
    drop(held);
    let calls = fs::read_to_string(format!("{home}/calls")).unwrap();
    answer["code"] = code.into();
    answer["calls"] = calls.lines().collect();
    answer["left"] = json!(left(home));
    answer["head"] = head(home).into();
    let marker = fs::read_to_string(format!("{home}/jarvis/marker")).unwrap();
    answer["marker"] = marker.into();
    if what.auto.is_some() {
        let settings = fs::read_to_string(format!("{home}/config/jarvis-host/config.toml"));
        answer["settings"] = settings.unwrap().into();
        answer["record"] = record(home);
    }
    serde_json::from_str(&answer.to_string().replace(home, "{home}")).unwrap()
}
