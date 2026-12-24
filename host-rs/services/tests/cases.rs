//! The cases in `contracts/cases/services.json`. `services.py` answers those about
//! the model the same (`tests/test_services_cases.py`).

mod laid_out;

use std::{fs, os::unix::fs::symlink};

use jarvis_program::pyjson;
use jarvis_services::{
    Mode, Place, Refused, Strata, due_expert_seed, model_name, model_title, read_run_config,
    reads_pictures, stranded_files, strata_profile, units, write_strata_profile,
};
use serde_json::{Map, Value, json};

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
    laid_out::lay_out(home, case, runs);
    let place = laid_out::place(home, false, case);
    let settings = case["settings"].as_str().unwrap_or_default();
    let file = place.settings_file();
    let file = file.strip_prefix(&format!("{home}/")).unwrap();
    laid_out::write(home, file, &settings.into());
    let read = place.settings().unwrap();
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

/// Runs `does` in the home of a model whose engine learns which experts are used, with what is
/// written for its server and with the file the engine learns into.
fn learns(does: impl Fn(&dyn Fn() -> Result<String, String>, &str, &Place)) {
    let cases = include_str!("../../../contracts/cases/services.json");
    let cases: Value = serde_json::from_str(cases).unwrap();
    let mut learning = cases["cases"].as_array().unwrap().iter();
    let case = learning.find(|case| case["ask"] == "expert_seed" && case["gives"].is_array());
    let case = case.unwrap();
    let home = tempfile::tempdir().unwrap();
    let home = home.path().to_str().unwrap();
    answer(home, case, &cases["runs"]);
    let place = laid_out::place(home, false, case);
    let strata = Strata::of(&place.settings().unwrap().values, Mode::Normal);
    let learned = case["gives"][1].as_str().unwrap().replace("{home}", home);
    let writes = || write_strata_profile(&strata, &place).map_err(|why| format!("{why:?}"));
    does(&writes, &learned, &place);
}

#[test]
fn what_the_engine_learns_starts_from_a_copy_once_and_is_kept() {
    learns(|writes, learned, place| {
        writes().unwrap();
        assert_eq!(fs::read_to_string(learned).unwrap(), "x");
        let first = fs::read_to_string(place.profile_file()).unwrap();
        fs::write(learned, "from requests").unwrap();
        writes().unwrap();
        assert_eq!(fs::read_to_string(learned).unwrap(), "from requests");
        assert_eq!(fs::read_to_string(place.profile_file()).unwrap(), first);
    });
}

#[test]
fn nothing_is_written_when_the_engine_has_nowhere_to_learn() {
    learns(|writes, learned, place| {
        fs::create_dir_all(format!("{learned}/taken")).unwrap(); // it cannot be replaced
        let why = writes().unwrap_err();
        assert!(why.contains(learned), "{why}");
        assert!(!fs::exists(place.profile_file()).unwrap());
    });
}

#[test]
fn a_log_that_leads_elsewhere_stops_nothing_and_is_left_alone() {
    learns(|writes, _, place| {
        let elsewhere = format!("{}/elsewhere.log", place.config);
        fs::create_dir_all(&place.config).unwrap();
        fs::write(&elsewhere, "kept").unwrap();
        let rights = fs::metadata(&elsewhere).unwrap().permissions();
        fs::create_dir_all(&place.state).unwrap();
        symlink(&elsewhere, place.strata_log()).unwrap();
        writes().unwrap();
        assert_eq!(fs::metadata(&elsewhere).unwrap().permissions(), rights);
        assert_eq!(fs::read_to_string(&elsewhere).unwrap(), "kept");
    });
}
