//! The voices Jarvis can speak with: Kokoro's and BlueTTS's from `contracts/voices.json`, and the
//! user's own from `[audio]`. `jarvis_host/voices.py` finds the same ones.

use std::sync::LazyLock;

use serde::Deserialize;
use serde_json::{Map, Value};

use crate::{
    check::number_in,
    words::{filled, strip},
};

pub static CATALOGUE: LazyLock<Catalogue> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/voices.json"))
        .expect("contracts/voices.json is what this program was built with")
});

#[derive(Deserialize)]
pub struct Catalogue {
    /// The voices that `female` and `male` mean.
    pub female: String,
    pub male: String,
    blend: Blend,
    /// What the first letter of a Kokoro voice says, and the second.
    accents: Map<String, Value>,
    genders: Map<String, Value>,
    kokoro: Vec<Stock>,
    pub(crate) bluetts: Vec<Stock>,
    said: Map<String, Value>,
}

/// How many voices one blend may have.
#[derive(Deserialize)]
struct Blend {
    least: usize,
    most: usize,
}

#[derive(Deserialize)]
pub(crate) struct Stock {
    pub id: String,
    #[serde(default)]
    gender: String,
    #[serde(default)]
    grade: String,
    about: String,
}

impl Catalogue {
    pub fn said(&self, name: &str, about: &[(&str, &str)]) -> String {
        filled(self.said[name].as_str().unwrap_or_default(), about)
    }
}

/// What speaks with a voice.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Engine {
    Kokoro,
    BlueTts,
    PocketTts,
    Rvc,
}

impl Engine {
    /// How the settings name one of its voices.
    pub const fn prefix(self) -> &'static str {
        match self {
            Self::Kokoro => "kokoro:",
            Self::BlueTts => "bluetts:",
            Self::PocketTts => "pockettts:",
            Self::Rvc => "rvc:",
        }
    }

    /// Its name in the settings and in the contract.
    fn key(self) -> &'static str {
        self.prefix().trim_end_matches(':')
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Voice {
    pub engine: Engine,
    pub id: String,
    pub accent: String,
    pub gender: String,
    pub grade: String,
    pub about: String,
}

impl Voice {
    /// The voice as `audio.voice` takes it.
    pub fn setting(&self) -> String {
        format!("{}{}", self.engine.prefix(), self.id)
    }

    /// The name by which it is chosen.
    pub fn choice(&self) -> String {
        match self.engine {
            Engine::Kokoro => self.id.clone(),
            _ => self.setting(),
        }
    }

    /// The name people hear, such as `Heart` for `af_heart`.
    pub fn name(&self) -> String {
        match self.engine {
            Engine::Rvc => self.id.clone(),
            Engine::BlueTts | Engine::PocketTts => capital(&self.id),
            Engine::Kokoro => match blend_parts(&self.id) {
                Some(parts) => {
                    let names: Vec<_> = parts.iter().map(|(id, _)| plain(id)).collect();
                    names.join(" and ")
                }
                None => plain(&self.id),
            },
        }
    }

    /// What it is, in a few words.
    pub fn summary(&self) -> String {
        let engine = CATALOGUE.said.get(self.engine.key());
        let mut about = vec![
            ("accent", &*self.accent),
            ("gender", &self.gender),
            ("about", &self.about),
        ];
        let name = match self.engine {
            Engine::Kokoro => "kokoro",
            Engine::Rvc if self.about.is_empty() => {
                let own = CATALOGUE.said("rvc_own", &[]);
                return CATALOGUE.said("rvc", &[("about", &own)]);
            }
            Engine::Rvc => "rvc",
            Engine::BlueTts | Engine::PocketTts => {
                about.push(("engine", engine.and_then(Value::as_str).unwrap_or_default()));
                match self.gender.is_empty() {
                    true => "own_engine",
                    false => "own_engine_gender",
                }
            }
        };
        CATALOGUE.said(name, &about)
    }
}

fn capital(name: &str) -> String {
    let (first, rest) = name.split_at(name.chars().next().map_or(0, char::len_utf8));
    first.to_uppercase() + &rest.to_lowercase()
}

fn plain(id: &str) -> String {
    capital(id.split_once('_').map_or(id, |(_, name)| name))
}

/// Kokoro's voices, the finest first by accent and gender.
pub fn kokoro() -> impl Iterator<Item = Voice> {
    let letter = |of: &Map<String, Value>, id: &str, at: usize| {
        let named = id.get(at..=at).and_then(|letter| of.get(letter)?.as_str());
        named.unwrap_or_default().to_owned()
    };
    CATALOGUE.kokoro.iter().map(move |one| Voice {
        engine: Engine::Kokoro,
        id: one.id.clone(),
        accent: letter(&CATALOGUE.accents, &one.id, 0),
        gender: letter(&CATALOGUE.genders, &one.id, 1),
        grade: one.grade.clone(),
        about: one.about.clone(),
    })
}

/// The voices of BlueTTS and Pocket TTS, the user's own after those that come with them. `audio` is
/// that section of the settings.
pub fn of_engines(audio: &Value) -> Vec<Voice> {
    let stock = CATALOGUE.bluetts.iter().map(|one| Voice {
        engine: Engine::BlueTts,
        id: one.id.clone(),
        accent: CATALOGUE.said("bluetts", &[]),
        gender: one.gender.clone(),
        grade: "v3".into(),
        about: one.about.clone(),
    });
    let own = [Engine::BlueTts, Engine::PocketTts].map(|engine| {
        let key = engine.key();
        own(audio, engine).into_iter().map(move |mut voice| {
            if voice.accent.is_empty() {
                voice.accent = CATALOGUE.said(key, &[]);
            }
            if voice.about.is_empty() {
                voice.about = CATALOGUE.said(&format!("{key}_own"), &[]);
            }
            voice.grade = "custom".into();
            voice
        })
    });
    stock.chain(own.into_iter().flatten()).collect()
}

/// The user's voices that another one's speech is converted to.
pub fn rvc(audio: &Value) -> Vec<Voice> {
    own(audio, Engine::Rvc)
}

/// The user's own voices for an engine, by name.
fn own(audio: &Value, engine: Engine) -> Vec<Voice> {
    let voices = audio[engine.key()]["voices"].as_object();
    let mut voices: Vec<_> = voices
        .into_iter()
        .flatten()
        .map(|(id, voice)| {
            let text = |key: &str| voice[key].as_str().unwrap_or_default().to_owned();
            Voice {
                engine,
                id: id.clone(),
                accent: text("accent"),
                gender: text("gender"),
                grade: "RVC".into(),
                about: text("about"),
            }
        })
        .collect();
    voices.sort_by(|one, other| one.id.cmp(&other.id));
    voices
}

/// Every voice, in the order they are listed.
pub fn all(audio: &Value) -> Vec<Voice> {
    let mut voices: Vec<_> = kokoro().collect();
    voices.extend(of_engines(audio));
    voices.extend(rvc(audio));
    voices
}

/// The voice that is called `name`: by its ID or its plain name, with or without its engine before
/// it, `female` or `male` for the default of each, or a blend of listed voices.
pub fn find(name: &str, audio: &Value) -> Option<Voice> {
    let wanted = strip(name).to_lowercase();
    for engine in [Engine::Rvc, Engine::BlueTts, Engine::PocketTts] {
        if wanted.starts_with(engine.prefix()) {
            return all(audio)
                .into_iter()
                .find(|voice| voice.engine == engine && voice.setting() == wanted);
        }
    }
    if let Some(parts) = blend_parts(&wanted) {
        return blended(&parts);
    }
    let (bare, is_kokoro) = match wanted.strip_prefix(Engine::Kokoro.prefix()) {
        Some(bare) => (bare, true),
        None => (&*wanted, false),
    };
    let bare = match bare {
        "female" => &CATALOGUE.female,
        "male" => &CATALOGUE.male,
        bare => bare,
    };
    let is_called = |voice: &Voice| voice.name().to_lowercase() == bare;
    let found = kokoro().find(|voice| voice.id == bare || is_called(voice));
    if found.is_some() || is_kokoro {
        return found;
    }
    let mut others = of_engines(audio);
    others.extend(rvc(audio));
    let by_id = others.iter().position(|voice| voice.id == bare);
    let at = by_id.or_else(|| others.iter().position(is_called))?;
    Some(others.swap_remove(at))
}

/// The voices of a blend, `<id>*<weight>+<id>*<weight>…`, the heaviest first, with weights that add
/// up to 1. A weight that is left out is 1. `None` for what is no blend of listed voices.
fn blend_parts(text: &str) -> Option<Vec<(String, f64)>> {
    let text = strip(text).to_lowercase();
    let text = text.strip_prefix(Engine::Kokoro.prefix()).unwrap_or(&text);
    if !text.contains('+') {
        return None;
    }
    let mut parts: Vec<(String, f64)> = Vec::new();
    for part in text.split('+') {
        let (id, weight) = strip(part).split_once('*').unwrap_or((strip(part), ""));
        let (id, weight) = (strip(id), strip(weight));
        let weight = match weight {
            "" => 1.0,
            weight => number_in(weight)?,
        };
        let is_listed = CATALOGUE.kokoro.iter().any(|one| one.id == id);
        let is_new = parts.iter().all(|(other, _)| other != id);
        if !(weight > 0.0 && weight.is_finite() && is_listed && is_new) {
            return None;
        }
        parts.push((id.to_owned(), weight));
    }
    let Blend { least, most } = CATALOGUE.blend;
    if !(least..=most).contains(&parts.len()) {
        return None;
    }
    let total: f64 = parts.iter().map(|(_, weight)| weight).sum();
    for (_, weight) in &mut parts {
        *weight /= total;
    }
    parts.sort_by(|(_, one), (_, other)| other.total_cmp(one));
    Some(parts)
}

/// The voice of a blend. `None` when a share is too small to be written: read again it would be no
/// blend, and nothing could speak with it.
fn blended(parts: &[(String, f64)]) -> Option<Voice> {
    let listed: Vec<_> = kokoro().collect();
    let of = |id: &str| listed.iter().find(|voice| voice.id == id);
    let heaviest = of(&parts.first()?.0)?;
    let same = parts
        .iter()
        .all(|(id, _)| of(id).is_some_and(|voice| voice.gender == heaviest.gender));
    let written = parts.iter().map(|(id, weight)| {
        let weight = format!("{weight:.2}");
        (weight != "0.00").then(|| format!("{id}*{weight}"))
    });
    let written: Vec<_> = written.collect::<Option<_>>()?;
    let shares = parts.iter().map(|(id, weight)| {
        let percent = (weight * 100.0).round_ties_even().to_string();
        CATALOGUE.said("share", &[("percent", &percent), ("name", &plain(id))])
    });
    let shares: Vec<_> = shares.collect();
    Some(Voice {
        engine: Engine::Kokoro,
        id: written.join("+"),
        accent: heaviest.accent.clone(),
        gender: if same { &heaviest.gender } else { "mixed" }.to_owned(),
        grade: "blend".into(),
        about: CATALOGUE.said("blend", &[("shares", &shares.join(", "))]),
    })
}
