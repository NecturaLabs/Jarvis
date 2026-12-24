//! The languages Jarvis hears and speaks, from `contracts/languages.json` and `[audio]`.
//! `jarvis_host/languages.py` goes by the same.

use std::{collections::HashMap, path::Path, sync::LazyLock};

use serde::Deserialize;
use serde_json::Value;

use crate::{
    definition::{DEFINITION, Named},
    folders::pure,
    gguf, voices,
    words::{filled, quoted, strip},
};

static LISTED: LazyLock<Listed> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/languages.json"))
        .expect("contracts/languages.json is what this program was built with")
});

#[derive(Deserialize)]
struct Listed {
    /// The languages Whisper hears, by their code.
    whisper: Named<String>,
    /// Those that only other models hear.
    others: Named<String>,
    /// What each other model hears.
    models: HashMap<String, Vec<String>>,
    /// Which of those a GGUF file is, by how its name begins.
    gguf_names: Vec<(String, String)>,
    /// The same by what the file says of itself.
    gguf_architectures: HashMap<String, String>,
    whisper_engines: Vec<String>,
    /// The languages of Kokoro besides English.
    spoken: Named<Spoken>,
    said: HashMap<String, String>,
}

#[derive(Deserialize)]
struct Spoken {
    name: String,
}

impl Listed {
    fn model(&self, name: &str) -> Vec<&str> {
        self.models[name].iter().map(String::as_str).collect()
    }
}

fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LISTED.said[name], about)
}

/// What turns speech into text, and the languages it hears.
pub struct Engine {
    pub name: String,
    pub model: String,
    /// `None` when it cannot be told.
    pub codes: Option<Vec<&'static str>>,
    /// Where they are known from, or why they are not.
    pub why: String,
}

/// The languages of a GGUF model that only its own file can tell of, and how they are known.
fn of_file(model: &str) -> (Option<Vec<&'static str>>, String) {
    let is_file = model.starts_with('/');
    let kind = is_file.then(|| gguf::architecture(Path::new(model)));
    let kind = kind.flatten().unwrap_or_default();
    match LISTED.gguf_architectures.get(&kind) {
        Some(known) => {
            let why = said("gguf_architecture", &[("architecture", &kind)]);
            (Some(LISTED.model(known)), why)
        }
        None => (None, said("gguf_unknown", &[])),
    }
}

impl Engine {
    /// What `audio`, a section of the settings, sets.
    pub fn of(audio: &Value) -> Self {
        let text = |key: &str| audio[key].as_str().unwrap_or_default().to_owned();
        let engine = |name: &str, model: &str, codes, why| Self {
            name: name.to_owned(),
            model: model.to_owned(),
            codes,
            why,
        };
        if !text("speech_server").is_empty() {
            return engine("speech server", "", None, said("speech_server", &[]));
        }
        let (name, model) = (text("transcribe_engine"), text("transcribe_model"));
        let file = file_name(&model);
        let small = file.to_lowercase();
        let (codes, why) = if LISTED.whisper_engines.contains(&name) {
            if small.contains(".en") || small.contains("distil") {
                let why = said("whisper_english", &[("model", &file)]);
                (Some(LISTED.model("english")), why)
            } else {
                let all = LISTED.whisper.0.iter().map(|(code, _)| &**code);
                (Some(all.collect()), said("whisper", &[]))
            }
        } else {
            match &*name {
                "gguf" => {
                    let mut known = LISTED.gguf_names.iter();
                    match known.find(|(start, _)| small.starts_with(start)) {
                        Some((_, known)) => (Some(LISTED.model(known)), said("gguf_name", &[])),
                        None => of_file(&model),
                    }
                }
                "parakeet" if small.contains("-v3") => {
                    (Some(LISTED.model("parakeet_v3")), said("parakeet_v3", &[]))
                }
                "parakeet" if small.contains("-v2") => {
                    (Some(LISTED.model("english")), said("parakeet_v2", &[]))
                }
                "parakeet" => (None, said("parakeet_unknown", &[])),
                "sensevoice" => (Some(LISTED.model("sensevoice")), said("sensevoice", &[])),
                "moonshine" if matches!(&*small, "tiny" | "base") => {
                    let why = said("moonshine", &[("model", &small)]);
                    (Some(LISTED.model("english")), why)
                }
                name => (None, said("engine_unknown", &[("engine", name)])),
            }
        };
        engine(&name, &model, codes, why)
    }

    /// Its name as it is written when none is set, which is Whisper.
    pub fn called(&self) -> &str {
        match &*self.name {
            "" => "whisper",
            name => name,
        }
    }

    /// The engine and the model as one says them.
    pub fn shown(&self) -> String {
        let file = file_name(&self.model);
        let model = if file.is_empty() { &self.model } else { &file };
        strip(&format!("{} {model}", self.called())).to_owned()
    }

    /// Whether it hears a language, or `None` when that cannot be told.
    pub fn hears(&self, code: &str) -> Option<bool> {
        self.codes.as_ref().map(|codes| codes.contains(&code))
    }
}

/// The last part of a path.
fn file_name(path: &str) -> String {
    let path = pure(path);
    match path.rsplit('/').next() {
        Some(name) if name != "." => name.to_owned(),
        _ => String::new(),
    }
}

fn known(code: &str) -> Option<&'static str> {
    let name = LISTED.whisper.get(code).or_else(|| LISTED.others.get(code));
    name.map(String::as_str)
}

/// A language's name, or its code when it has none here.
pub fn name_of(code: &str) -> &str {
    known(code).unwrap_or(code)
}

/// The languages Jarvis speaks, by code: English, and with a voice of Kokoro's its others.
pub fn spoken(audio: &Value) -> Vec<(&'static str, &'static str)> {
    let voice = audio["voice"].as_str().unwrap_or_default();
    let base = voice
        .strip_prefix(voices::Engine::Rvc.prefix())
        .and_then(|name| audio["rvc"]["voices"][name]["base"].as_str());
    let is_kokoro = base
        .unwrap_or(voice)
        .starts_with(voices::Engine::Kokoro.prefix());
    let others = LISTED.spoken.0.iter().filter(|_| is_kokoro);
    let others = others.map(|(code, one)| (&**code, &*one.name));
    [("en", "English")].into_iter().chain(others).collect()
}

/// The code of a language as somebody writes it: in small letters, without a region.
pub fn heard_code(text: &str) -> String {
    let code = strip(text).to_lowercase().replace('_', "-");
    code.split('-').next().unwrap_or_default().to_owned()
}

/// The languages heard with `code` after them, or why Jarvis cannot hear it.
///
/// # Errors
///
/// The speech model does not hear it, nobody calls a language so, or there are too many.
pub fn added(heard: &[String], code: &str, engine: &Engine) -> Result<Vec<String>, String> {
    let mut heard = heard.to_vec();
    if heard.iter().any(|one| one == code) {
        return Ok(heard);
    }
    match engine.hears(code) {
        Some(false) => {
            let about = [
                ("engine", &*engine.shown()),
                ("name", name_of(code)),
                ("code", code),
                ("why", &engine.why),
            ];
            return Err(said("not_heard", &about));
        }
        None if known(code).is_none() => {
            return Err(said("no_language", &[("code", &quoted(code))]));
        }
        _ => {}
    }
    let most = DEFINITION.settings.at("audio.transcribe_languages");
    if let Some(most) = most.and_then(|key| key.limits.max_length)
        && heard.len() >= most
    {
        return Err(said("too_many", &[("most", &most.to_string())]));
    }
    heard.push(code.to_owned());
    Ok(heard)
}

/// The languages heard without `code`.
///
/// # Errors
///
/// It is the only one.
pub fn removed(heard: &[String], code: &str) -> Result<Vec<String>, String> {
    if heard == [code] {
        return Err(said("only_one", &[("name", name_of(code))]));
    }
    Ok(heard.iter().filter(|one| *one != code).cloned().collect())
}
