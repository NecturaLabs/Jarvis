//! The settings commands without a value: `speed`, `pc-audio` and `wake` say how it is set.

use std::{collections::BTreeSet, fs, path::Path};

use jarvis_program::pyjson;
use jarvis_services::{Place, general};
use jarvis_settings::definition::{DEFINITION, Kind};
use regex::Regex;
use serde_json::{Map, Value};

use crate::{
    agent,
    line::{LINE, filled},
    overview,
    status::Settings,
};

/// What a command says, or `None` for Python.
pub fn answer(
    name: &str,
    for_agent: bool,
    Settings { values, notes }: &Settings,
    place: &Place,
) -> Option<String> {
    let audio = &values["audio"];
    let lines = match name {
        "speed" => {
            let speed = &audio["speech_speed"];
            if for_agent {
                let default = DEFINITION.settings.at("audio.speech_speed")?;
                let mut fields = Map::new();
                fields.insert("speech_speed".into(), speed.clone());
                fields.insert("default".into(), default.default.clone()?);
                return Some(agent::told(name, fields, notes, 0));
            }
            vec![said("speed", &[("speed", &general(speed.as_f64()?, 6))])]
        }
        "pc-audio" => {
            let summary = overview::audio(audio, Path::new(&place.state))?;
            vec![overview::said("pc_audio", &[("summary", &summary)])]
        }
        "wake" => wake(audio, Path::new(values["data_dir"].as_str()?))?,
        _ => return None,
    };
    let lines = lines.join("\n");
    Some(match for_agent {
        true => agent::lines(name, &lines, notes, 0),
        false => lines + "\n",
    })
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
