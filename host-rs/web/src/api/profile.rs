//! What an account tells its Jarvis to be like, and the voices to choose from: `webchat/profile.py`.
//!
//! The settings are an ordinary `config.toml` in the account's own folder, of which the page shows and
//! changes three. A worker can write there, so the folder is held open while it is worked in, and a
//! file is never reached through a link.

use std::{
    io::{self, Read as _, Write as _},
    os::fd::OwnedFd,
    path::Path,
};

use http::StatusCode;
use jarvis_contracts::{Json, TEXTS};
use jarvis_settings::{
    folders::Folders,
    newest, parse,
    voices::{self, CATALOGUE, Engine, Voice},
    write::changed,
};
use jarvis_system::until::Until;
use rustix::{
    fs::{FlockOperation, Mode, OFlags, flock, fsync},
    io::Errno,
};
use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::{Answer, Api, Asked, Said};
use crate::store::{
    access::Identity,
    hex,
    inside::{self, Inside},
    random,
};

const SAID: Json = TEXTS.at("profile");
const NAME: &str = "config.toml";
/// Python takes the same one (`config.save`).
const LOCK: &str = ".config.toml.lock";
const LARGEST: u64 = 1024 * 1024;
const PRIVATE: Mode = Mode::RUSR.union(Mode::WUSR);
/// Between two tries for the lock.
const LOOK: std::time::Duration = std::time::Duration::from_millis(20);

/// What the Python server tells of the settings, which this program does not read yet.
#[derive(Deserialize)]
pub struct Told {
    /// The owner's own voices that can speak here, as `audio` in the settings has them.
    pub audio: Value,
    /// What an account's Jarvis is when nobody chose: as the settings say it, and as it is shown.
    pub usual: String,
    pub shown: String,
    /// How long a save waits for another one.
    pub wait_s: f64,
}

/// Why nothing was read or saved. What it said may repeat a setting, so it is not kept.
#[derive(Debug)]
enum Wrong {
    Settings,
    File,
}

impl From<io::Error> for Wrong {
    fn from(_: io::Error) -> Self {
        Self::File
    }
}

impl From<jarvis_settings::Refused> for Wrong {
    fn from(_: jarvis_settings::Refused) -> Self {
        Self::Settings
    }
}

/// The settings file of an account, in its folder that is held open.
struct File {
    folder: Inside,
}

impl File {
    fn text(&self) -> io::Result<String> {
        let mut file = match self.folder.file(NAME, OFlags::RDONLY) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(String::new()),
            file => file?,
        };
        if !file.metadata()?.is_file() {
            return Err(io::ErrorKind::InvalidData.into());
        }
        let mut text = String::new();
        let read = (&mut file).take(LARGEST + 1).read_to_string(&mut text)?;
        if read as u64 > LARGEST {
            return Err(io::ErrorKind::FileTooLarge.into());
        }
        Ok(text)
    }

    /// Keeps every other save out until the lock is dropped.
    fn lock(&self, until: Until) -> io::Result<OwnedFd> {
        let flags = OFlags::RDWR | OFlags::CREATE;
        let lock = self.folder.file_with(LOCK, flags, PRIVATE)?;
        loop {
            match flock(&lock, FlockOperation::NonBlockingLockExclusive) {
                Err(Errno::WOULDBLOCK) if !until.is_over() => std::thread::sleep(LOOK),
                Err(Errno::WOULDBLOCK) => return Err(io::ErrorKind::TimedOut.into()),
                locked => return Ok(locked.map(|()| lock.into())?),
            }
        }
    }

    /// Replaces a file whole, so that a reader sees the old one or the new one.
    fn write(&self, name: &str, text: &str) -> io::Result<()> {
        let chance = random::<8>().map_err(io::Error::other)?;
        let new = format!(".{name}.{}.tmp", hex(&chance));
        let flags = OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL;
        let mut file = self.folder.file_with(&new, flags, PRIVATE)?;
        let written = file
            .write_all(text.as_bytes())
            .and_then(|()| Ok(fsync(&file)?))
            .and_then(|()| self.folder.rename(&new, name));
        if written.is_err() {
            let _ = self.folder.remove(&*new); // what counts is the error
        }
        written
    }
}

fn text<'a>(settings: &'a Map<String, Value>, section: &str, name: &str) -> &'a str {
    settings[section][name].as_str().unwrap_or_default()
}

/// A voice as the list of the settings shows it.
fn shown(voice: &Voice) -> Value {
    let about = voice.about.trim();
    let about = about.trim_end_matches('.');
    let mut letters = about.chars();
    let about = match letters.next() {
        Some(first) => format!("{}{}.", first.to_uppercase(), letters.as_str()),
        None => String::new(),
    };
    let languages = match voice.engine {
        Engine::BlueTts => "bluetts_languages",
        _ => "languages",
    };
    let group = match &*voice.accent {
        "" => CATALOGUE.said("own_group", &[]),
        accent => format!("{accent} {}", voice.gender),
    };
    json!({
        "id": voice.setting(),
        "name": voice.name(),
        "engine": voice.engine.prefix().trim_end_matches(':'),
        "gender": voice.gender,
        "accent": voice.accent,
        "languages": CATALOGUE.said(languages, &[]),
        "group": group,
        "about": about,
        "grade": voice.grade,
    })
}

/// The settings of the account whose folder is `profile`, if they can be read.
pub fn settings_in(profile: &Path) -> Option<Map<String, Value>> {
    settings_file(profile, &Folders::of_user()?).ok()
}

fn settings_file(profile: &Path, folders: &Folders) -> Result<Map<String, Value>, Wrong> {
    let folder = Inside::open(profile, "config/jarvis");
    let text = match folder {
        Err(error) if error.kind() == io::ErrorKind::NotFound => String::new(),
        folder => File { folder: folder? }.text()?,
    };
    Ok(parse(&text, folders)?.values)
}

fn folders() -> anyhow::Result<Folders> {
    Folders::of_user().ok_or_else(|| anyhow::anyhow!("no home folder"))
}

impl Api {
    /// Every voice there is to choose from.
    fn voices(&self) -> impl Iterator<Item = Voice> {
        voices::kokoro().chain(voices::of_engines(&self.settled.audio))
    }

    /// What Jarvis is, in the words that the page shows.
    fn personality<'a>(&'a self, settings: &'a Map<String, Value>) -> &'a str {
        match text(settings, "persona", "personality") {
            usual if usual == self.settled.usual => &self.settled.shown,
            own => own,
        }
    }

    pub(super) fn profile(&self, _: &Asked<'_>, user: &Identity) -> Answer {
        let folders = folders()?;
        let usual = parse("", &folders)
            .map_err(|_| anyhow::anyhow!("the usual settings cannot be read"))?
            .values;
        let Ok(settings) = settings_file(&self.folder_of(user), &folders) else {
            let words = SAID.at("unread").words();
            return Ok(Said::error(StatusCode::CONFLICT, words));
        };
        let has_spotify = self.offers_spotify();
        let profile = json!({
            "defaults": {
                "personality": self.personality(&usual),
                "voice": text(&usual, "audio", "voice"),
                "fallback_voice": text(&usual, "audio", "fallback_voice"),
            },
            "name": text(&settings, "persona", "name"),
            "personality": self.personality(&settings),
            "voice": text(&settings, "audio", "voice"),
            "fallback_voice": text(&settings, "audio", "fallback_voice"),
            "voices": self.voices().map(|voice| shown(&voice)).collect::<Vec<_>>(),
            "spotify": has_spotify,
            "spotify_linked": has_spotify && self.has_spotify(&user.profile),
        });
        Ok(Said::json(StatusCode::OK, &profile))
    }

    pub(super) fn change_profile(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let folders = folders()?;
        if self.save_profile(&asked.body, user, &folders).is_err() {
            let words = SAID.at("invalid").words();
            return Ok(Said::error(StatusCode::BAD_REQUEST, words));
        }
        // It is saved: a note of it that fails takes nothing back.
        self.access.did(&user.profile, "Updated settings")?;
        Ok(Said::json(StatusCode::OK, &json!({})))
    }

    fn save_profile(
        &self,
        body: &Map<String, Value>,
        user: &Identity,
        folders: &Folders,
    ) -> Result<(), Wrong> {
        let folder = inside::made(&self.folder_of(user), ["config", "jarvis"])?;
        folder.close_to_others()?;
        let file = File { folder };
        let wait = std::time::Duration::from_secs_f64(self.settled.wait_s);
        let _lock = file.lock(Until::after(wait))?;
        let old_text = file.text()?;
        let old = parse(&old_text, folders)?;
        let said = |name: &str, section: &str| match body.get(name) {
            None => Ok(text(&old.values, section, name).to_owned()),
            Some(said) => said.as_str().map(str::to_owned).ok_or(Wrong::Settings),
        };
        let personality = said("personality", "persona")?;
        let (voice, fallback) = (said("voice", "audio")?, said("fallback_voice", "audio")?);
        let is_known = |wanted: &str| self.voices().any(|voice| voice.setting() == wanted);
        let is_short = personality.chars().count() <= LONGEST_PERSONALITY;
        if !is_short || !is_known(&voice) || !(fallback.is_empty() || is_known(&fallback)) {
            return Err(Wrong::Settings);
        }
        let changes = [
            (
                &["persona", "personality"][..],
                crate::words::strip(&personality).into(),
            ),
            (&["audio", "voice"][..], voice.into()),
            (&["audio", "fallback_voice"][..], fallback.into()),
        ];
        let new = changed(&old_text, &changes, folders)?;
        if old.migration.found < newest() && !old_text.trim().is_empty() {
            let beside = format!("{NAME}.v{}.bak", old.migration.found);
            if !file.folder.has(&beside) {
                file.write(&beside, &old_text)?;
            }
        }
        Ok(file.write(NAME, &new)?)
    }
}

const LONGEST_PERSONALITY: usize = jarvis_contracts::LIMITS
    .at("personality")
    .at("characters")
    .whole();
