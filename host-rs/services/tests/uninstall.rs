//! The cases in `contracts/cases/uninstall.json`: what an uninstall does, says and leaves behind, as
//! recorded from the Python it was first written in.

mod laid_out;

use std::{
    fs::{self, Permissions},
    os::unix::fs::{PermissionsExt as _, symlink},
    path::Path,
};

use jarvis_services::{
    lifecycle::Talk,
    uninstall::{Asked, Uninstall},
};
use serde_json::{Value, json};

const STAND_IN: &str = concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../contracts/cases/systemctl.sh"
);

/// What Python's reader of JSON says about a lone `{`, and what Rust's says. All else is the same.
const OF_BROKEN_JSON: [&str; 2] = [
    "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
    "EOF while parsing an object at line 1 column 1",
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

/// Notes what is below `folder`: a folder's name ends in a slash, a link's in an at sign.
fn left(home: &str, folder: &Path, found: &mut Vec<String>) {
    for entry in fs::read_dir(folder).unwrap() {
        let path = entry.unwrap().path();
        let name = path
            .strip_prefix(home)
            .unwrap()
            .to_str()
            .unwrap()
            .to_owned();
        if ["bin", "units", "calls"].contains(&name.split('/').next().unwrap()) {
            continue;
        }
        if path.is_symlink() {
            found.push(format!("{name}@"));
        } else if path.is_dir() {
            found.push(format!("{name}/"));
            left(home, &path, found);
        } else {
            found.push(name);
        }
    }
}

fn answer(home: &str, case: &Value, runs: &Value) -> Value {
    laid_out::lay_out(home, case, runs);
    for (unit, state) in case["units"].as_object().into_iter().flatten() {
        let state = format!("{}\n", state.as_str().unwrap());
        laid_out::write(home, &format!("units/{unit}"), &state.into());
    }
    for folder in ["units/", "bin/"] {
        laid_out::write(home, folder, &"".into());
    }
    // A link: a copy that is just written cannot be run while another test starts a program.
    symlink(STAND_IN, format!("{home}/bin/systemctl")).unwrap();
    let rights: Vec<_> = case["rights"].as_object().into_iter().flatten().collect();
    let set = |name: &str, rights: u32| {
        fs::set_permissions(format!("{home}/{name}"), Permissions::from_mode(rights)).unwrap();
    };
    for (name, mode) in &rights {
        set(
            name,
            u32::from_str_radix(mode.as_str().unwrap(), 8).unwrap(),
        );
    }
    let mut place = laid_out::place(home, false, case);
    let runs_from = case["runs_from"].as_str();
    let runs_from = runs_from.unwrap_or("state/jarvis-host/checkout/.venv");
    place.python = format!("{home}/{runs_from}/bin/python");

    let given = |flag: &str| {
        let flags = case["flags"].as_array().unwrap();
        flags.iter().any(|one| one == flag)
    };
    let mut asked = String::new();
    let mut ask = |question: &str| {
        asked.push_str(question);
        for (file, holds) in case["meanwhile"].as_object().into_iter().flatten() {
            let _ = fs::remove_file(format!("{home}/{file}"));
            laid_out::write(home, file, holds);
        }
        case["typed"].as_str().unwrap_or_default().to_owned()
    };
    // An agent is not asked, though it may run at a terminal.
    let may_ask = case["typed"].is_string() && !given("agent");
    let mut said = Said::default();
    let mut uninstall = Uninstall {
        place: &place,
        talk: &mut said,
        ask: may_ask.then_some(&mut ask),
    };
    let (code, told) = uninstall.run(Asked {
        yes: given("yes"),
        remove_config: given("remove_config"),
        remove_data: given("remove_data"),
        remove_models: given("remove_models"),
    });
    for (name, _) in &rights {
        if Path::new(home).join(name).is_dir() {
            set(name, 0o755);
        }
    }
    let calls = fs::read_to_string(format!("{home}/calls")).unwrap_or_default();
    let mut files = Vec::new();
    left(home, Path::new(home), &mut files);
    files.sort();
    let answer = json!({
        "code": code,
        // The question stands where Python's `input` shows it.
        "out": with_question(&said.out, &asked),
        "err": said.err,
        "calls": calls.lines().collect::<Vec<_>>(),
        "answer": told,
        "left": files,
    });
    serde_json::from_str(&answer.to_string().replace(home, "{home}")).unwrap()
}

/// Puts the question before the first line that follows it.
fn with_question(out: &str, asked: &str) -> String {
    let after = [
        "ok   stopped",
        "ok   removed",
        "Nothing was removed",
        "FAIL",
    ];
    let at = after.iter().filter_map(|line| out.find(line)).min();
    let (before, rest) = out.split_at(at.unwrap_or(out.len()));
    format!("{before}{asked}{rest}")
}

#[test]
fn every_uninstall_does_what_python_does() {
    let cases = include_str!("../../../contracts/cases/uninstall.json");
    let [python, rust] = OF_BROKEN_JSON;
    let cases: Value = serde_json::from_str(&cases.replace(python, rust)).unwrap();
    let mut wrong = Vec::new();
    for case in cases["cases"].as_array().unwrap() {
        let home = tempfile::tempdir().unwrap();
        let got = answer(home.path().to_str().unwrap(), case, &cases["runs"]);
        for (what, asked) in case["does"].as_object().unwrap() {
            if got[what] != *asked {
                let about = &case["about"];
                wrong.push(format!("{about}: {what}\n{}\nnot\n{asked}", got[what]));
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
