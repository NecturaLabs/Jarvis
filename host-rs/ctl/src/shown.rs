//! The settings commands without a value: each says how it is set, and `voice` and `language` what
//! there is to choose from.

use std::{collections::BTreeSet, fs, io, path::Path};

use jarvis_program::pyjson;
use jarvis_services::{Place, general};
use jarvis_settings::{
    definition::{DEFINITION, Kind},
    languages::{self, Engine, name_of},
    voices::{self, CATALOGUE, Voice},
};
use regex::Regex;
use serde_json::{Map, Value, json};

use crate::{
    agent,
    door::{Done, Undone},
    forget::marked,
    journal::takes_colour,
    line::{LINE, filled},
    overview,
    status::Settings,
};

/// What a command says.
pub fn answer(
    name: &str,
    for_agent: bool,
    Settings { values, notes }: &Settings,
    place: &Place,
) -> Done<String> {
    let audio = &values["audio"];
    let told = |fields| Ok(agent::told(name, fields, notes, 0));
    let lines = match name {
        "speed" => {
            let speed = &audio["speech_speed"];
            if for_agent {
                let default = DEFINITION.settings.at("audio.speech_speed");
                let default = default.and_then(|speed| speed.default.clone());
                let mut fields = Map::new();
                fields.insert("speech_speed".into(), speed.clone());
                fields.insert("default".into(), default.unwrap_or_default());
                return told(fields);
            }
            vec![said(
                "speed",
                &[("speed", &general(speed.as_f64().unwrap_or(1.0), 6))],
            )]
        }
        "pc-audio" => {
            let summary = overview::audio(audio, Path::new(&place.state));
            vec![overview::said("pc_audio", &[("summary", &summary)])]
        }
        "wake" => wake(values),
        "voice" if for_agent => return told(voice_fields(audio)),
        "voice" => voices(audio),
        "language" => {
            let engine = Engine::of(audio);
            if for_agent {
                return told(language_fields(audio, &engine));
            }
            languages(audio, &engine)
        }
        _ => return Err(Undone::fault()),
    };
    let lines = lines.join("\n");
    Ok(match for_agent {
        true => agent::lines(name, &lines, notes, 0),
        false => lines + "\n",
    })
}

pub fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.shown.said[name], about)
}

/// Every voice with what it sounds like, and a mark on the one in use.
fn voices(audio: &Value) -> Vec<String> {
    let current = audio["voice"].as_str().unwrap_or_default();
    let bare = |voice: &str| {
        let kokoro = voices::Engine::Kokoro.prefix();
        voice.strip_prefix(kokoro).unwrap_or(voice).to_owned()
    };
    let line = |line: &str, voice: &Voice| {
        let about = [
            ("mark", if voice.setting() == current { "*" } else { " " }),
            ("name", &*voice.choice()),
            ("accent", &*voice.accent),
            ("gender", &*voice.gender),
            ("grade", &*voice.grade),
            ("about", &*voice.about),
        ];
        said(line, &about)
    };
    let mut lines = vec![said("voice", &[("name", &bare(current))])];
    for mut voice in voices::kokoro() {
        if voice.id == CATALOGUE.female {
            voice.about += &said("voice_female", &[]);
        } else if voice.id == CATALOGUE.male {
            voice.about += &said("voice_male", &[]);
        }
        lines.push(line("voice_listed", &voice));
    }
    let engines = voices::of_engines(audio);
    lines.extend(engines.iter().map(|voice| line("voice_of_engine", voice)));
    for mut voice in voices::rvc(audio) {
        let base = &audio["rvc"]["voices"][&voice.id]["base"];
        let base = bare(base.as_str().unwrap_or_default());
        let about = match &*voice.about {
            "" => String::new(),
            about => said("voice_rvc_about", &[("about", about)]),
        };
        voice.about = said("voice_converts", &[("about", &about), ("base", &base)]);
        voice.accent = said("voice_rvc", &[]);
        (voice.gender, voice.grade) = Default::default();
        lines.push(line("voice_listed", &voice));
    }
    lines.push(said("voice_grades", &[]));
    lines
}

/// The same for an agent.
pub fn voice_fields(audio: &Value) -> Map<String, Value> {
    let current = &audio["voice"];
    let usual = DEFINITION.settings.at("audio.voice");
    let usual = usual.and_then(|voice| voice.default.clone());
    let usual = usual.unwrap_or_default();
    let all = voices::all(audio);
    let all = all.iter().map(|voice| {
        json!({
            "id": voice.choice(),
            "name": voice.name(),
            "accent": voice.accent,
            "gender": voice.gender,
            "grade": voice.grade,
            "about": voice.about,
            "current": *current == voice.setting(),
            "default": usual == voice.setting(),
        })
    });
    let fields = [("voice", current.clone()), ("voices", all.collect())];
    Map::from_iter(fields.map(|(name, value)| (name.to_owned(), value)))
}

/// The languages speech is heard in.
pub fn heard(audio: &Value) -> Vec<String> {
    let heard = audio["transcribe_languages"].as_array().into_iter();
    let heard = heard.flatten().filter_map(Value::as_str);
    heard.map(str::to_owned).collect()
}

/// The languages Jarvis hears, each held against the speech model, and those it speaks.
fn languages(audio: &Value, engine: &Engine) -> Vec<String> {
    let heard = heard(audio);
    let mut lines = vec![said("heard", &[("engine", &engine.shown())])];
    for code in &heard {
        let mut line = said("heard_one", &[("code", code), ("name", name_of(code))]);
        if engine.hears(code) == Some(false) {
            line += &said("heard_not", &[("why", &engine.why)]);
        }
        lines.push(line);
    }
    match &engine.codes {
        None => {
            let mark = marked("note", "36", takes_colour(&io::stdout()));
            let why = said("heard_unknown", &[("why", &engine.why)]);
            lines.push(format!("{mark} {why}"));
        }
        Some(codes) => {
            let more = codes
                .iter()
                .filter(|&&code| !heard.iter().any(|one| one == code));
            let more = more.count();
            if more > 0 {
                lines.push(said("heard_more", &[("more", &more.to_string())]));
            }
        }
    }
    let spoken = languages::spoken(audio);
    let names: Vec<_> = spoken.iter().map(|(_, name)| *name).collect();
    lines.push(said("spoken", &[("names", &names.join(", "))]));
    let more = if names.len() > 1 {
        "spoken_asked"
    } else {
        "spoken_piper"
    };
    lines.push(said(more, &[]));
    lines
}

/// The same for an agent.
pub fn language_fields(audio: &Value, engine: &Engine) -> Map<String, Value> {
    let heard = heard(audio);
    let heard = heard.iter().map(
        |code| json!({"code": code, "name": name_of(code), "engine_hears": engine.hears(code)}),
    );
    let spoken = languages::spoken(audio).into_iter();
    let spoken = spoken.map(|(code, name)| json!({"code": code, "name": name}));
    let codes = engine.codes.clone().map(|mut codes| {
        codes.sort_unstable();
        codes
    });
    let engine = json!({
        "engine": engine.called(),
        "model": engine.model,
        "languages": codes,
        "source": engine.why,
    });
    let fields = [
        ("heard", heard.collect()),
        ("spoken", spoken.collect()),
        ("engine", engine),
    ];
    Map::from_iter(fields.map(|(name, value)| (name.to_owned(), value)))
}

/// Which engine hears the wake word, and each model: on or off, and one that is on without a file.
pub fn wake(values: &Map<String, Value>) -> Vec<String> {
    let audio = &values["audio"];
    let data = Path::new(values["data_dir"].as_str().unwrap_or_default());
    let on = audio["wake_words"].as_array().into_iter().flatten();
    let on: Vec<&str> = on.filter_map(Value::as_str).collect();
    let own = |name: &str| audio["wake_thresholds"].get(name).and_then(Value::as_f64);
    let summary = if audio["wake_engine"] == "azure" {
        let model = audio["azure_keyword_model"].as_str();
        let model = model.filter(|model| !model.is_empty());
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
        let threshold = pyjson::repr(audio["wake_threshold"].as_f64().unwrap_or_default());
        let about = [
            ("words", &*on.join(", ")),
            ("threshold", &threshold),
            ("own", &own),
        ];
        said("livekit", &about)
    };
    let folder = data.join(&LINE.shown.wake_folder);
    let found = models(&folder).unwrap_or_default();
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
            false => said("wake_no_file", &[("file", &file.to_string_lossy())]),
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
    lines
}

/// The names of the wake word models in a folder. `None` when nobody knows how one is called.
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
