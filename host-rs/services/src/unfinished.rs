//! The note of an update that is being made.
//!
//! It is written before the first service stops, and it goes once the update is done or undone. So
//! one that is there while no update runs is of an update that was cut short, by a power cut say,
//! and the next one goes by it. `unfinished.py` reads and writes the same file.

use std::{
    collections::BTreeMap,
    fs::{self, File},
    io,
    path::Path,
};

use base64::{Engine as _, engine::general_purpose::STANDARD};
use jarvis_program::pyjson;
use serde::{Deserialize, Serialize};

use crate::{contract::of_updates, files, place::Place, update::alone};

const VERSION: u64 = 1;

/// What an update that is cut short leaves to the next one.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Unfinished {
    version: u64,
    /// The start of the computer it was made in. What is off since a later one is off by itself.
    boot: String,
    /// The services that ran before it.
    pub ran: Vec<String>,
    /// How the checkout was to move. An update of Strata has none.
    pub moves: Option<Moves>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct Moves {
    pub before: String,
    pub target: String,
    /// The build of the Rust programs that `before` runs, when `target` runs another one.
    pub programs_before: Option<String>,
    /// The files of the services as they were, by name.
    pub files: BTreeMap<String, Kept>,
}

/// A file as it was. `None` when there was none.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Kept {
    held: Option<String>,
    pub rights: u32,
}

impl Kept {
    pub fn of(held: Option<&[u8]>, rights: u32) -> Self {
        Self {
            held: held.map(|held| STANDARD.encode(held)),
            rights,
        }
    }

    pub fn held(&self) -> io::Result<Option<Vec<u8>>> {
        let held = self.held.as_ref().map(|held| STANDARD.decode(held));
        held.transpose().map_err(io::Error::other)
    }
}

impl Unfinished {
    pub fn new(ran: &[&str], moves: Option<Moves>) -> Self {
        Self {
            version: VERSION,
            boot: boot(),
            ran: ran.iter().map(|&name| name.to_owned()).collect(),
            moves,
        }
    }

    /// One that nothing is known of but that it is there.
    pub fn unknown() -> Self {
        Self {
            boot: String::new(),
            ..Self::new(&[], Some(Moves::default()))
        }
    }

    /// Whether the computer still runs as it did when the update was cut short.
    pub fn is_of_this_start(&self) -> bool {
        !self.boot.is_empty() && self.boot == boot()
    }

    /// Whether its commits and builds are such names, which become words of a command and paths.
    fn is_plain(&self) -> bool {
        self.moves.as_ref().is_none_or(|moves| {
            let names = [&moves.before, &moves.target];
            let mut names = names.into_iter().chain(&moves.programs_before);
            names.all(|name| name.len() >= 40 && name.bytes().all(|byte| byte.is_ascii_hexdigit()))
        })
    }

    /// Writes it down, for good: a power cut right after this leaves it there.
    ///
    /// # Errors
    ///
    /// It cannot be written.
    pub fn write(&self, place: &Place) -> io::Result<()> {
        let whole = serde_json::to_value(self)?;
        files::write_private(&file(place), &pyjson::indented(&whole))?;
        File::open(place.live_state())?.sync_all()
    }
}

/// The kernel's name for this start of the computer.
fn boot() -> String {
    let boot = fs::read_to_string("/proc/sys/kernel/random/boot_id");
    boot.unwrap_or_default().trim().to_owned()
}

pub fn file(place: &Place) -> String {
    format!("{}/update-unfinished.json", place.live_state())
}

/// Whether there is one, of an update that is being made or was cut short.
pub fn is_there(place: &Place) -> bool {
    fs::symlink_metadata(file(place)).is_ok()
}

/// Whether an update was cut short, and none is made now.
pub fn is_left(place: &Place) -> bool {
    is_there(place) && alone(place).is_ok() && is_there(place)
}

/// Reads it.
///
/// # Errors
///
/// It is not the user's own private file, or not what this version writes.
pub fn read(place: &Place) -> io::Result<Option<Unfinished>> {
    let Some(text) = files::read_private(&file(place))? else {
        return Ok(None);
    };
    let left: Unfinished = serde_json::from_str(&text)?;
    match left.version == VERSION && left.is_plain() {
        true => Ok(Some(left)),
        false => Err(io::Error::other(of_updates("note_version", &[]))),
    }
}

/// Takes it away.
///
/// # Errors
///
/// It cannot be deleted.
pub fn remove(place: &Place) -> io::Result<()> {
    match fs::remove_file(file(place)) {
        Err(why) if why.kind() != io::ErrorKind::NotFound => Err(why),
        _ => Ok(()),
    }
}

/// Takes it away if it was only about services, which run again.
///
/// # Errors
///
/// It cannot be deleted.
pub fn services_are_back(place: &Place) -> io::Result<()> {
    match read(place) {
        Ok(Some(left)) if left.moves.is_none() => remove(place),
        _ => Ok(()),
    }
}

/// The user turned the services off, so the next update must not start them. While an update is made
/// it is that one's own.
///
/// # Errors
///
/// It cannot be written.
pub fn turned_off(place: &Place) -> io::Result<()> {
    if !is_there(place) || !Path::new(&place.live_state()).is_dir() {
        return Ok(());
    }
    let Ok(_alone) = alone(place) else {
        return Ok(());
    };
    match read(place) {
        Ok(Some(left)) if left.moves.is_none() => remove(place),
        Ok(Some(left)) => Unfinished {
            ran: Vec::new(),
            ..left
        }
        .write(place),
        // Nothing is started by one that cannot be read.
        _ => Ok(()),
    }
}
