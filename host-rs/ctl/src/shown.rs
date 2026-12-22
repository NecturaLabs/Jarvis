//! The settings commands without a value: `speed`, `pc-audio` and `wake` say how it is set.

use std::{collections::BTreeSet, fs, path::Path};

use jarvis_program::pyjson;
use jarvis_services::general;
use jarvis_settings::definition::{DEFINITION, Kind};
use regex::Regex;
use serde_json::{Map, Value};

use crate::{
    line::{LINE, filled},
    overview, status,
};

/// What a command says, or `None` for Python.
pub fn answer(name: &str, agent: bool, state: &Path) -> Option<String> {
    let settings = status::settings()?;
    let audio = &settings["audio"];
    let lines = match name {
        "speed" => {
            let speed = &audio["speech_speed"];
            if agent {
                let default = DEFINITION.settings.at("audio.speech_speed")?;
                let mut fields = Map::new();
                fields.insert("speech_speed".into(), speed.clone());
                fields.insert("default".into(), default.default.clone()?);
                return Some(for_an_agent(name, fields, None));
            }
            vec![said("speed", &[("speed", &general(speed.as_f64()?, 6))])]
        }
        "pc-audio" => {
            let summary = overview::audio(audio, state)?;
            vec![overview::said("pc_audio", &[("summary", &summary)])]
        }
        "wake" => wake(audio, Path::new(settings["data_dir"].as_str()?))?,
        _ => return None,
    };
    if !agent {
        return Some(lines.join("\n") + "\n");
    }
    // Python takes colours out and breaks a line where a letter of the user's says so.
    let plain = lines.iter().all(|line| {
        !line.contains(|letter: char| letter.is_control() || "\u{2028}\u{2029}".contains(letter))
    });
    plain.then(|| for_an_agent(name, Map::new(), Some(lines)))
}

/// One line of JSON: the fields of a command that has some, or else the lines it says.
fn for_an_agent(name: &str, fields: Map<String, Value>, lines: Option<Vec<String>>) -> String {
    let mut whole = Map::new();
    whole.insert("command".into(), name.into());
    whole.extend(fields);
    whole.insert("ok".into(), true.into());
    whole.insert("exit".into(), 0.into());
    if let Some(lines) = lines {
        whole.insert("output".into(), lines.into());
        whole.insert("errors".into(), Value::Array(Vec::new()));
    }
    pyjson::dumps_letters(&Value::Object(whole)) + "\n"
}

fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.shown.said[name], about)
}

/// Which engine hears the wake word, and each model: on or off, and one that is on without a file.
fn wake(audio: &Value, data: &Path) -> Option<Vec<String>> {
    let on: Vec<&str> = audio["wake_words"]
        .as_array()?
        .iter()
        .map(Value::as_str)
        .collect::<Option<_>>()?;
    let own = |name: &str| audio["wake_thresholds"].get(name).and_then(Value::as_f64);
    let summary = if audio["wake_engine"] == "azure" {
        let model = Some(audio["azure_keyword_model"].as_str()?).filter(|model| !model.is_empty());
        said(
            "azure",
            &[("model", model.unwrap_or(&said("azure_not_set", &[])))],
        )
    } else {
        let own = |name: &&str| {
            let threshold = pyjson::repr(own(name)?);
            Some(said(
                "livekit_own",
                &[("name", name), ("threshold", &threshold)],
            ))
        };
        let own: String = on.iter().filter_map(own).collect();
        let threshold = pyjson::repr(audio["wake_threshold"].as_f64()?);
        let about = [
            ("words", &*on.join(", ")),
            ("threshold", &threshold),
            ("own", &own),
        ];
        said("livekit", &about)
    };
    let folder = data.join(&LINE.shown.wake_folder);
    let found = models(&folder)?;
    let mut lines = vec![said("wake", &[("summary", &summary)])];
    for name in found
        .iter()
        .map(String::as_str)
        .chain(on.iter().copied())
        .collect::<BTreeSet<_>>()
    {
        let threshold = own(name).map_or_else(String::new, |own| {
            said("wake_own", &[("threshold", &pyjson::repr(own))])
        });
        let file = folder.join(format!("{name}{}", LINE.shown.wake_suffix));
        let missing = match found.contains(name) {
            true => String::new(),
            false => said("wake_no_file", &[("file", file.to_str()?)]),
        };
        let state = if on.contains(&name) {
            "wake_on"
        } else {
            "wake_off"
        };
        lines.push(said(
            state,
            &[
                ("name", name),
                ("threshold", &threshold),
                ("missing", &missing),
            ],
        ));
    }
    Some(lines)
}

/// The names of the wake word models in a folder.
fn models(folder: &Path) -> Option<BTreeSet<String>> {
    let Kind::List { of } = &DEFINITION.settings.at("audio.wake_words")?.kind else {
        return None;
    };
    let form = Regex::new(of.limits.pattern.as_ref()?).ok()?;
    let mut found = BTreeSet::new();
    // Without the folder, or the right to read it, there are none.
    for file in fs::read_dir(folder).into_iter().flatten().flatten() {
        let name = file.file_name();
        let name = name
            .to_str()
            .and_then(|name| name.strip_suffix(&LINE.shown.wake_suffix));
        if let Some(name) = name
            && form.is_match(name)
            && !name.ends_with('\n')
            && file.path().is_file()
        {
            found.insert(name.to_owned());
        }
    }
    Some(found)
}
