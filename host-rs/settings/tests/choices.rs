//! The voices and languages there are to choose from, by the cases that Python answers too
//! (`tests/test_choices_cases.py`).

use std::path::PathBuf;

use jarvis_settings::{
    folders::Folders,
    languages::{Engine, added, heard_code, removed, spoken},
    parse, voices,
};
use serde_json::{Map, Value, json};

fn cases(text: &str) -> Value {
    serde_json::from_str(text).unwrap()
}

/// `[audio]` as the settings give it with these values in the file.
fn audio(set: &Map<String, Value>) -> Value {
    let folder = |name: &str| PathBuf::from("/home/a").join(name);
    let folders = Folders {
        home: folder(""),
        config: folder(".config"),
        state: folder(".local/state"),
        data: folder(".local/share"),
    };
    let changes: Vec<_> = set
        .iter()
        .map(|(key, value)| (["audio", key.as_str()], value.clone()))
        .collect();
    let changes: Vec<_> = changes
        .iter()
        .map(|(way, value)| (&way[..], value.clone()))
        .collect();
    let file = jarvis_settings::write::changed("", &changes, &folders).unwrap();
    parse(&file, &folders).unwrap().values["audio"].take()
}

#[test]
fn a_voice_is_found_by_every_name_it_has() {
    let cases = cases(include_str!("../../../contracts/cases/voices.json"));
    let audio = audio(cases["audio"].as_object().unwrap());
    for case in cases["found"].as_array().unwrap() {
        let name = case["name"].as_str().unwrap();
        let found = voices::find(name, &audio).map(|voice| {
            json!({
                "setting": voice.setting(),
                "choice": voice.choice(),
                "called": voice.name(),
                "accent": voice.accent,
                "gender": voice.gender,
                "grade": voice.grade,
                "summary": voice.summary(),
            })
        });
        assert_eq!(found.unwrap_or_default(), case["is"], "{name}");
    }
}

#[test]
fn a_language_is_held_against_what_the_speech_model_hears() {
    let voices = cases(include_str!("../../../contracts/cases/voices.json"));
    let cases = cases(include_str!("../../../contracts/cases/languages.json"));
    for written in cases["written"].as_array().unwrap() {
        let text = written[0].as_str().unwrap();
        assert_eq!(heard_code(text), written[1].as_str().unwrap());
    }
    for case in cases["engines"].as_array().unwrap() {
        let mut set = voices["audio"].as_object().unwrap().clone();
        set.extend(case["set"].as_object().unwrap().clone());
        let audio = audio(&set);
        let engine = Engine::of(&audio);
        let heard: Vec<String> =
            serde_json::from_value(audio["transcribe_languages"].clone()).unwrap();
        let count = engine.codes.as_ref().map(Vec::len);
        let codes: Vec<_> = spoken(&audio).iter().map(|(code, _)| *code).collect();
        let told = json!([engine.shown(), count, engine.why, codes]);
        let asked = json!([case["shown"], case["count"], case["why"], case["spoken"]]);
        assert_eq!(told, asked, "{case}");
        let said = |done: Result<Vec<String>, String>| done.map_or_else(Value::from, Value::from);
        for (code, after) in case["add"].as_object().unwrap() {
            assert_eq!(said(added(&heard, code, &engine)), *after, "{case}");
        }
        for (code, after) in case["remove"].as_object().unwrap() {
            assert_eq!(said(removed(&heard, code)), *after, "{case}");
        }
    }
}

#[test]
fn a_model_whose_file_is_not_there_is_not_guessed_at() {
    let set = json!({"transcribe_engine": "gguf", "transcribe_model": "/nonexistent/own.gguf"});
    assert_eq!(Engine::of(&audio(set.as_object().unwrap())).codes, None);
}
