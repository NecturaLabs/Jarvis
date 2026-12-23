//! Puts an update to a home with a real checkout, and says what came of it.

use std::{
    cell::RefCell,
    collections::BTreeMap,
    env,
    fs::{self, Permissions},
    os::unix::fs::{PermissionsExt as _, symlink},
    path::{Path, PathBuf},
    process::Command,
};

use jarvis_services::{
    lifecycle::Talk,
    runner::Runner,
    steps::Steps,
    units::{JARVIS, STRATA},
    update::{Asked, run},
};
use serde_json::{Map, Value, json};

use crate::{held, laid_out};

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

fn script(home: &str, name: &str, script: &str) {
    let text = fs::read_to_string(format!("{CASES}/{script}")).unwrap();
    laid_out::write(home, name, &text.into());
    let path = Path::new(home).join(name);
    fs::set_permissions(path, Permissions::from_mode(0o755)).unwrap();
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
    script(home, "jarvis/.venv/bin/python", "updated.sh");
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

/// Makes the update of a case in its home.
pub fn go(home: &str, case: &Value) -> Value {
    let mut place = laid_out::place(home, false, case);
    place.meminfo = format!("{home}/meminfo").into();
    place.cgroups = format!("{home}/cgroup").into();
    let asked = |word: &str| case["asked"].as_array().unwrap().contains(&word.into());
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
        quiet: asked("quiet"),
    };
    let by_timer = asked("timer");
    let what = Asked {
        apply: asked("apply"),
        by_timer,
        uv: by_timer.then(|| format!("{home}/bin/uv")),
    };
    let held = held::by_others(home, case);
    let code = run(&mut steps, &what);
    drop(held);
    let calls = fs::read_to_string(format!("{home}/calls")).unwrap();
    let answer = json!({
        "code": code,
        "out": said.out,
        "err": said.err,
        "calls": calls.lines().collect::<Vec<_>>(),
        "audited": audited.into_inner(),
        "left": left(home),
        "head": head(home),
        "marker": fs::read_to_string(format!("{home}/jarvis/marker")).unwrap(),
    });
    serde_json::from_str(&answer.to_string().replace(home, "{home}")).unwrap()
}
