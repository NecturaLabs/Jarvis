//! The two profiles, `live` and `sandbox` (ADR 0043): which one was chosen, and choosing one.
//!
//! The sandbox has folders of its own inside live's and shares only what is not about the user: the
//! model server, the microphone and speakers, and the downloaded models and voices. A process runs in
//! one profile from its start to its end, so a choice counts from the next start on.

use std::{
    fs, io,
    path::{Path, PathBuf},
};

use jarvis_settings::{folders as settings, words::strip};
use serde_json::{Map, Value, json};
use toml_edit::{Array, DocumentMut, InlineTable, Item, Value as Written};

use crate::{
    contract::{CONTRACT, said},
    files::{self, PRIVATE},
    place::Place,
    python::trouble,
};

pub const LIVE: &str = "live";
pub const SANDBOX: &str = "sandbox";
/// The model server's key, without which the sandbox cannot reach the server it shares.
const KEY: &str = "strata.env";

/// The folders of live and of the sandbox. Each has settings and state.
struct Folders {
    live: [String; 2],
    sandbox: [String; 2],
}

impl Folders {
    fn of(place: &Place) -> Self {
        let live = [
            format!("{}/{}", place.config_home, crate::place::APP),
            place.live_state(),
        ];
        let sandbox = live.each_ref().map(|folder| format!("{folder}/{SANDBOX}"));
        Self { live, sandbox }
    }
}

fn file(place: &Place) -> String {
    format!("{}/profile", place.live_state())
}

/// The profile the user chose: live without a choice that can be read.
pub fn chosen(place: &Place) -> &'static str {
    let text = fs::read_to_string(file(place));
    match text.is_ok_and(|text| strip(&text) == SANDBOX) {
        true => SANDBOX,
        false => LIVE,
    }
}

/// The place of the profile the user chose, for a command that begins. A sandbox whose folders hold a
/// link is left, which is what is returned then: live is chosen again, and the logs of both note it.
///
/// `audit` writes to the log in a state folder.
///
/// # Errors
///
/// There is no home folder, or the path of one is no text.
pub fn enter(
    python: &Path,
    audit: &mut dyn FnMut(&Path, &Value),
) -> Result<(Place, Option<String>), String> {
    let folders = settings::Folders::of_user().ok_or_else(|| said("no_home", &[]))?;
    let place = |sandbox| {
        let place = Place::new(&folders, sandbox, python);
        place.ok_or_else(|| said("path_no_text", &[]))
    };
    let live = place(false)?;
    if chosen(&live) != SANDBOX {
        return Ok((live, None));
    }
    let sandbox = place(true)?;
    let Some(link) = link(&sandbox) else {
        return Ok((sandbox, None));
    };
    let link = link.to_string_lossy().into_owned();
    // One that cannot be written is said again by the next command.
    let written = files::write(&file(&live), format!("{LIVE}\n").as_bytes(), PRIVATE);
    if written.is_ok() {
        note(&live, SANDBOX, LIVE, "link", audit);
    }
    Ok((live, Some(said("profile_link", &[("link", link)]))))
}

/// Notes in the logs of both profiles that another one was chosen.
fn note(place: &Place, was: &str, to: &str, source: &str, audit: &mut dyn FnMut(&Path, &Value)) {
    let event = json!({"event": "profile_switched", "was": was, "to": to, "source": source});
    let Folders { live, sandbox } = Folders::of(place);
    for state in [&live[1], &sandbox[1]] {
        audit(Path::new(state), &event);
    }
}

/// The profile that a place is of.
pub fn name(place: &Place) -> &'static str {
    if place.sandbox { SANDBOX } else { LIVE }
}

/// The first link that is a folder of the sandbox or lies in it: what is written through it lands
/// elsewhere, maybe in live's folders. A folder that cannot be read holds nothing to follow.
pub fn link(place: &Place) -> Option<PathBuf> {
    let folders = Folders::of(place).sandbox;
    folders.iter().find_map(|folder| linked(Path::new(folder)))
}

fn linked(folder: &Path) -> Option<PathBuf> {
    if folder.is_symlink() {
        return Some(folder.to_owned());
    }
    let mut ahead = vec![folder.to_owned()];
    while let Some(folder) = ahead.pop() {
        for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
            match entry.file_type() {
                Ok(kind) if kind.is_symlink() => return Some(entry.path()),
                Ok(kind) if kind.is_dir() => ahead.push(entry.path()),
                _ => {}
            }
        }
    }
    None
}

/// Chooses a profile, and notes that in the logs of both. Returns the one that was chosen before.
/// Nothing changes for a process that runs.
///
/// `audit` writes to the log in a state folder.
///
/// # Errors
///
/// A file cannot be read or written, or a link lies in the folders of the sandbox. The words are for the
/// user.
pub fn choose(
    place: &Place,
    to: &'static str,
    source: &str,
    audit: &mut dyn FnMut(&Path, &Value),
) -> Result<&'static str, String> {
    let was = chosen(place);
    if to == SANDBOX {
        provide(place)?;
    }
    let path = file(place);
    let written = files::write(&path, format!("{to}\n").as_bytes(), PRIVATE);
    written.map_err(|why| trouble(&why, &path))?;
    note(place, was, to, source, audit);
    Ok(was)
}

/// Makes the folders of the sandbox, and gives it the key of the server it shares. It reads nothing of
/// live's by itself, so the key is copied each time it is chosen.
fn provide(place: &Place) -> Result<(), String> {
    if let Some(link) = link(place) {
        let link = link.to_string_lossy().into_owned();
        return Err(said("profile_link", &[("link", link)]));
    }
    let Folders { live, sandbox } = Folders::of(place);
    for folder in &sandbox {
        files::private_folder(Path::new(folder)).map_err(|why| trouble(&why, folder))?;
    }
    seed(&live[0], &sandbox[0])?;
    let [from, to] = [&live[1], &sandbox[1]].map(|folder| format!("{folder}/{KEY}"));
    let read = |path: &str| files::read_private(path).map_err(|why| trouble(&why, path));
    if let Some(key) = read(&from)?
        && read(&to)?.as_ref() != Some(&key)
    {
        files::write_private(&to, &key).map_err(|why| trouble(&why, &to))?;
    }
    Ok(())
}

/// Gives a sandbox without settings those of live that are the computer's, once: where the models are,
/// the server, the microphone, the wake words and the voice. Without live's it has the usual ones.
fn seed(live: &str, sandbox: &str) -> Result<(), String> {
    let target = format!("{sandbox}/config.toml");
    if fs::symlink_metadata(&target).is_ok() {
        return Ok(());
    }
    let Ok(text) = fs::read_to_string(format!("{live}/config.toml")) else {
        return Ok(());
    };
    let Ok(mut settings) = text.parse::<DocumentMut>() else {
        return Ok(());
    };
    let known = &CONTRACT.sandbox;
    let has = |names: &[String], name: &str| names.iter().any(|one| one == name);
    settings.as_table_mut().retain(|name, item| match name {
        "audio" => match item.as_table_like_mut() {
            Some(audio) => {
                let names: Vec<_> = audio.iter().map(|(name, _)| name.to_owned()).collect();
                for name in names.iter().filter(|name| !has(&known.audio, name)) {
                    audio.remove(name);
                }
                !audio.is_empty()
            }
            None => false,
        },
        name if has(&known.tables, name) => item.is_table_like(),
        name => has(&known.keys, name),
    });
    if settings.iter().all(|(name, _)| name == "schema_version") {
        return Ok(());
    }
    let text = plain(&settings);
    files::write_private(&target, &text).map_err(|why| trouble(&why, &target))
}

/// The settings alone. What the user wrote beside them in live's file stays there, also in a list.
fn plain(settings: &DocumentMut) -> String {
    let mut new = DocumentMut::new();
    for (name, item) in settings.iter() {
        let Ok(value) = item.clone().into_value() else {
            continue;
        };
        new[name] = match bare(value) {
            Written::InlineTable(table) => Item::Table(table.into_table()),
            value => toml_edit::value(value),
        };
    }
    new.to_string()
}

/// A value without how it was written and without a comment.
fn bare(value: Written) -> Written {
    match value {
        Written::Array(list) => list.into_iter().map(bare).collect::<Array>().into(),
        Written::InlineTable(table) => table
            .into_iter()
            .map(|(name, value)| (name.to_string(), bare(value)))
            .collect::<InlineTable>()
            .into(),
        Written::String(text) => text.into_value().into(),
        Written::Integer(number) => number.into_value().into(),
        Written::Float(number) => number.into_value().into(),
        Written::Boolean(is) => is.into_value().into(),
        Written::Datetime(time) => time.into_value().into(),
    }
}

/// What an agent is told of the profiles: where Jarvis runs, and where it is moving to.
pub fn told(place: &Place) -> Map<String, Value> {
    let (here, chosen) = (name(place), chosen(place));
    let mut told = Map::from_iter([("profile".to_owned(), here.into())]);
    if chosen != here {
        told.insert("switching_to".into(), chosen.into());
    }
    told.insert("chosen".into(), chosen.into());
    told
}

/// The note that has the voice service restart itself once nobody speaks with it.
pub fn note_file(place: &Place) -> String {
    format!("{}/voice-restart-pending", place.state)
}

/// Leaves that note.
///
/// # Errors
///
/// It cannot be written.
pub fn leave_note(place: &Place) -> io::Result<()> {
    files::write(&note_file(place), b"profile switched\n", PRIVATE)
}
