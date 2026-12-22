//! The cases in `contracts/cases/services.json`, which `services.py` answers with the same bytes.

use std::{fs, path::Path};

use jarvis_program::pyjson;
use jarvis_services::{
    Mode, Place, Refused, Strata, due_expert_seed, model_name, model_title, read_run_config,
    reads_pictures, stranded_files, strata_profile, units,
};
use jarvis_settings::folders::Folders;
use serde_json::{Map, Value, json};

/// Of the computer every case runs on.
const PROCESSORS: usize = 12;

/// Writes one file. A name that ends in a slash is a folder, and what is no text is JSON.
fn write(home: &str, name: &str, holds: &Value) {
    let path = Path::new(home).join(name);
    if name.ends_with('/') {
        return fs::create_dir_all(path).unwrap();
    }
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let text = match holds {
        Value::String(text) => text.clone(),
        other => other.to_string(),
    };
    fs::write(path, text.replace("{home}", home)).unwrap();
}

fn lay_out(home: &str, case: &Value, runs: &Value) {
    if let Some(run) = case["run"].as_str().map(|name| &runs[name]) {
        let mut data = run["data"].as_object().unwrap().clone();
        data.extend(case["change"].as_object().cloned().unwrap_or_default());
        let data = data.into_iter().filter(|(_, value)| value != "gone");
        write(home, "install/run.json", &Value::Object(data.collect()));
        let missing = case["missing"].as_array().cloned().unwrap_or_default();
        for file in run["files"].as_array().unwrap() {
            if !missing.contains(file) {
                write(home, file.as_str().unwrap(), &"".into());
            }
        }
    }
    for (name, holds) in case["files"].as_object().into_iter().flatten() {
        write(home, name, holds);
    }
}

fn asked(home: &str, strata: &Strata, place: &Place, case: &Value) -> Result<Value, Refused> {
    let given = &case["with"];
    let value = given["value"].as_str().unwrap_or_default();
    Ok(match case["ask"].as_str().unwrap() {
        "exec_word" => units::exec_word(value, "value")?.into(),
        "exec_program" => units::exec_program(value, "program")?.into(),
        "environment_line" => units::environment_line("NAME", value)?.into(),
        "memory_limit" => units::memory_limit(value)?.into(),
        "strata_unit" => units::strata_unit(strata, place)?.into(),
        "jarvis_unit" => {
            let remote = given["remote"].as_bool().unwrap();
            units::jarvis_unit(place, remote, given["pinned"].as_u64().unwrap())?.into()
        }
        "speech_unit" => units::speech_unit(place)?.into(),
        "strata_profile" => {
            let profile = strata_profile(strata, place)?;
            (pyjson::indented(&profile.into()) + "\n").into()
        }
        "model" => json!({
            "name": model_name(strata),
            "title": model_title(strata),
            "pictures": reads_pictures(strata),
        }),
        "missing_files" => read_run_config(strata)?.missing_files().into(),
        "stranded_files" => {
            let gone = format!("{home}/{}", given["gone"].as_str().unwrap());
            stranded_files(strata, &gone).into()
        }
        "expert_seed" => match due_expert_seed(strata, place)? {
            Some((seed, learned)) => json!([seed, learned]),
            None => Value::Null,
        },
        ask => panic!("no such question: {ask}"),
    })
}

fn answer(home: &str, case: &Value, runs: &Value) -> Map<String, Value> {
    lay_out(home, case, runs);
    let folders = Folders {
        home: home.into(),
        config: format!("{home}/config").into(),
        state: format!("{home}/state").into(),
        data: format!("{home}/data").into(),
    };
    let python = format!("{home}/jarvis/.venv/bin/python");
    let mut place = Place::new(&folders, false, Path::new(&python)).unwrap();
    place.search = format!("{home}/bin").into();
    place.processors = PROCESSORS;
    let settings = case["settings"].as_str().unwrap_or_default();
    let read = jarvis_settings::parse(&settings.replace("{home}", home), &folders).unwrap();
    let mode = match case["mode"].as_str() {
        Some("coding") => Mode::Coding,
        _ => Mode::Normal,
    };
    let answer = match asked(home, &Strata::of(&read.values, mode), &place, case) {
        Ok(gives) => json!({"gives": gives}),
        Err(Refused(why)) => json!({"refused": why}),
    };
    serde_json::from_str(&answer.to_string().replace(home, "{home}")).unwrap()
}

#[test]
fn every_case_is_answered_as_python_does() {
    let cases = include_str!("../../../contracts/cases/services.json");
    let cases: Value = serde_json::from_str(cases).unwrap();
    let mut wrong = Vec::new();
    for case in cases["cases"].as_array().unwrap() {
        let home = tempfile::tempdir().unwrap();
        let got = answer(home.path().to_str().unwrap(), case, &cases["runs"]);
        for kind in ["gives", "refused"] {
            if got.get(kind) != case.get(kind) {
                let (got, asked) = (&got.get(kind), &case.get(kind));
                wrong.push(format!("{case}\n{kind}: {got:?}\nnot: {asked:?}"));
            }
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n\n"));
}
