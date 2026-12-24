//! The cases in `contracts/cases/setup.json`: what a setup does, says and leaves behind, as
//! recorded from the Python it was first written in.

mod held;
mod laid_out;

use std::{
    fs::{self, Permissions},
    os::unix::fs::{PermissionsExt as _, symlink},
    path::Path,
};

use jarvis_services::{
    lifecycle::Talk,
    setup::{Asked, Setup},
};
use serde::Deserialize as _;
use serde_json::{Map, Value, json};

const STAND_IN: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../contracts/cases/systemctl.sh"
);
/// What a case has before the setup and the setup never touches.
const LAID_OUT: [&str; 10] = [
    "here",
    "install",
    "bin",
    "units",
    "jarvis",
    "calls",
    "strata-home",
    "components",
    "packs",
    "models",
];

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

/// Hides a key that was just made, which is another one every time.
fn without_new_key(text: &str) -> String {
    let lines = text.split_inclusive('\n').map(|line| {
        let key = line.strip_prefix("STRATA_API_KEY=");
        let key = key.and_then(|key| key.strip_suffix('\n'));
        let new = key.is_some_and(|key| {
            let plain = |byte: u8| byte.is_ascii_alphanumeric() || b"-_".contains(&byte);
            key.len() == 43 && key.bytes().all(plain)
        });
        if new {
            "STRATA_API_KEY={a new key}\n"
        } else {
            line
        }
    });
    lines.collect()
}

/// Notes what is below `folder`: the rights and the text of a file, or where a link leads.
fn left(home: &str, folder: &Path, found: &mut Map<String, Value>) {
    for entry in fs::read_dir(folder).unwrap() {
        let path = entry.unwrap().path();
        let name = path.strip_prefix(home).unwrap().to_str().unwrap();
        if LAID_OUT.contains(&name.split('/').next().unwrap()) {
            continue;
        }
        if path.is_symlink() {
            let target = fs::read_link(&path).unwrap();
            found.insert(name.into(), json!(["link", target.to_str().unwrap()]));
            continue;
        }
        let rights = fs::metadata(&path).unwrap().permissions().mode();
        let rights = if rights & 0o077 == 0 {
            "private"
        } else {
            "open"
        };
        if path.is_dir() {
            found.insert(format!("{name}/"), json!([rights]));
            left(home, &path, found);
        } else {
            let text = fs::read_to_string(&path).unwrap();
            found.insert(name.into(), json!([rights, without_new_key(&text)]));
        }
    }
}

fn answer(home: &str, case: &Value, runs: &Value) -> Value {
    let write = |name: &str, holds: &str| laid_out::write(home, name, &holds.into());
    laid_out::lay_out(home, case, runs);
    let settings = case["settings"].as_str().unwrap_or_default();
    write("config/jarvis-host/config.toml", settings);
    for (unit, state) in case["units"].as_object().into_iter().flatten() {
        let state = format!("{}\n", state.as_str().unwrap());
        write(&format!("units/{unit}"), &state);
    }
    write("units/", "");
    write("here/", "");
    write("bin/", "");
    // A link: a copy that is just written cannot be run while another test starts a program.
    symlink(STAND_IN, format!("{home}/bin/systemctl")).unwrap();
    for (name, rights) in case["rights"].as_object().into_iter().flatten() {
        let rights = u32::from_str_radix(rights.as_str().unwrap(), 8).unwrap();
        fs::set_permissions(format!("{home}/{name}"), Permissions::from_mode(rights)).unwrap();
    }
    let asked = case["asked"].to_string().replace("{home}", home);
    let asked: Value = serde_json::from_str(&asked).unwrap();
    let place = laid_out::place(home, false, case);
    let mut said = Said::default();
    let mut key = || Ok(case["stdin"].as_str().unwrap_or_default().to_owned());
    let resolve = |host: &str| -> Vec<String> {
        let found = case["names"][host].as_array().cloned().unwrap_or_default();
        let found = found.iter().map(|one| one.as_str().unwrap().to_owned());
        found.collect()
    };
    let mut setup = Setup {
        place: &place,
        talk: &mut said,
        here: format!("{home}/here"),
        key: &mut key,
        resolve: &resolve,
    };
    let held = held::by_others(home, case);
    let code = setup.run(&Asked::deserialize(asked).unwrap());
    drop(held);
    if case["own_words"] == true
        && let Some(end) = said.err.find("run.json: ")
    {
        said.err.truncate(end);
    }
    let calls = fs::read_to_string(format!("{home}/calls")).unwrap_or_default();
    let mut files = Map::new();
    left(home, Path::new(home), &mut files);
    let answer = json!({
        "code": code,
        "out": said.out,
        "err": said.err,
        "calls": calls.lines().collect::<Vec<_>>(),
        "left": files,
    });
    serde_json::from_str(&answer.to_string().replace(home, "{home}")).unwrap()
}

#[test]
fn every_setup_does_what_python_does() {
    let cases = include_str!("../../../contracts/cases/setup.json");
    let cases: Value = serde_json::from_str(cases).unwrap();
    let mut wrong = Vec::new();
    for case in cases["cases"].as_array().unwrap() {
        let home = tempfile::tempdir().unwrap();
        let got = answer(home.path().to_str().unwrap(), case, &cases["runs"]);
        let about = &case["about"];
        for (what, asked) in case["does"].as_object().unwrap() {
            if what != "left" && got[what] != *asked {
                wrong.push(format!("{about}: {what}\n{}\nnot\n{asked}", got[what]));
            }
        }
        let asked = case["does"]["left"].as_object().unwrap();
        let asked: Map<_, _> = asked
            .iter()
            .map(|(name, holds)| {
                let mut holds = holds.clone();
                if let Some(text) = holds.get(1).and_then(Value::as_u64) {
                    holds[1] = cases["texts"][usize::try_from(text).unwrap()].clone();
                }
                (name.clone(), holds)
            })
            .collect();
        let found = got["left"].as_object().unwrap();
        let mut names: Vec<_> = asked.keys().chain(found.keys()).collect();
        names.sort();
        names.dedup();
        for name in names {
            let (got, asked) = (found.get(name), asked.get(name));
            if got != asked {
                wrong.push(format!("{about}: {name}\n{got:?}\nnot\n{asked:?}"));
            }
        }
    }
    assert!(
        wrong.is_empty(),
        "{} differences\n\n{}",
        wrong.len(),
        wrong.join("\n\n")
    );
}
