//! The settings of the Jarvis host: reads, checks and changes `config.toml`.
//!
//! What a key may be is not in this code but in `contracts/settings.json`, for Rust and Python
//! alike. `jarvis/config.py` read the file before. For one release it checks what this says
//! (`jarvis_host/settingscheck.py`).

pub mod address;
mod check;
pub mod definition;
pub mod folders;
mod gguf;
pub mod known;
pub mod languages;
mod migrate;
mod older;
mod rules;
pub mod voices;
pub mod words;
pub mod write;

use std::{fs, io, path::Path};

use serde_json::{Map, Value};
use toml_edit::{DocumentMut, TomlError};

pub use address::{is_private_address, is_this_computer};
use folders::Folders;
pub use migrate::{Migration, newest};
pub use rules::workspace;

/// The settings of a file, with the default of every key it does not name.
#[derive(Debug)]
pub struct Settings {
    /// Every key by section, in the order of the contract. An unset one is null.
    pub values: Map<String, Value>,
    /// What an older file needed to be read.
    pub migration: Migration,
}

/// Why a file cannot be used.
#[derive(Debug)]
pub struct Refused {
    /// What is wrong, in the words people see.
    pub said: String,
    /// The keys that are wrong, if it is about keys.
    pub keys: Vec<String>,
    /// What is wrong with each of them, without where it is.
    pub reasons: Vec<String>,
}

impl Refused {
    fn of_file(said: String) -> Self {
        let (keys, reasons) = (Vec::new(), Vec::new());
        Self {
            said,
            keys,
            reasons,
        }
    }
}

/// Reads the settings file at `path`. One that is not there gives the defaults.
///
/// # Errors
///
/// It cannot be read, or something in it is wrong.
pub fn load(path: &Path, folders: &Folders) -> Result<Settings, Refused> {
    let text = match fs::read_to_string(path) {
        Ok(text) => text,
        Err(error) if error.kind() == io::ErrorKind::NotFound => String::new(),
        Err(error) => return Err(Refused::of_file(format!("{}: {error}", path.display()))),
    };
    parse(&text, folders).map_err(|refused| Refused {
        said: format!("{}: {}", path.display(), refused.said),
        ..refused
    })
}

/// Reads the content of a settings file.
///
/// # Errors
///
/// It is not TOML, or something in it is wrong.
pub fn parse(text: &str, folders: &Folders) -> Result<Settings, Refused> {
    // A line may end as on Windows. Python, which read the file before, makes that one character.
    let mut file = parsed(&text.replace("\r\n", "\n").replace('\r', "\n"))?;
    let migration = migrate::migrate(&mut file).map_err(Refused::of_file)?;
    for section in &definition::DEFINITION.not_read {
        file.remove(section);
    }
    let read = check::read(file.as_table(), folders);
    let mut values = read.map_err(|problems| Refused {
        said: problems.to_string(),
        keys: problems.keys().map(str::to_owned).collect(),
        reasons: problems.reasons().map(str::to_owned).collect(),
    })?;
    drop_derived_address(&mut values);
    Ok(Settings { values, migration })
}

/// Drops an address of the model that only repeats the one Strata's port gives. Older versions
/// wrote it, and it would hold the model to that port when Strata's is changed.
fn drop_derived_address(values: &mut Map<String, Value>) {
    let strata = &values["strata"];
    // In the other modes a file with `model.base_url` was refused.
    let port = &strata["port"];
    let derived = format!("http://127.0.0.1:{port}/v1");
    let base = values
        .get_mut("model")
        .and_then(|model| model.get_mut("base_url"));
    if let Some(base) = base
        && *base == derived
    {
        *base = "".into();
    }
}

fn parsed(text: &str) -> Result<DocumentMut, Refused> {
    let file = text.parse::<DocumentMut>();
    let file = file.map_err(|error| not_toml(text, &error))?;
    let Some((why, at)) = older::refuses(text, &file) else {
        return Ok(file);
    };
    let said = at.map_or_else(|| why.to_owned(), |at| placed(text, why, at));
    Err(Refused::of_file(said))
}

fn not_toml(text: &str, error: &TomlError) -> Refused {
    let at = error.span().map_or(text.len(), |span| span.start);
    let why = error.message().lines().next().unwrap_or("not TOML");
    Refused::of_file(placed(text, why, at))
}

/// Why a file is no TOML, and where. The line itself is not shown: it may be private.
fn placed(text: &str, why: &str, at: usize) -> String {
    if at >= text.len() {
        return format!("{why} (at end of document)");
    }
    let before = &text[..text.floor_char_boundary(at)];
    let line = before.matches('\n').count() + 1;
    let column = before.rsplit('\n').next().unwrap_or_default();
    let column = column.chars().count() + 1;
    format!("{why} (at line {line}, column {column})")
}
