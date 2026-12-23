//! The program behind `jarvisctl`. It answers what it can and leaves the rest to Python (`door`).
//! For Python it also reads the settings (`jarvis_host/settingscheck.py`).

mod agent;
mod archive;
mod change;
mod control;
mod doctor;
mod door;
mod forget;
mod help;
mod journal;
mod line;
mod logs;
mod memory;
mod overview;
mod performance;
mod plugins;
mod private;
mod profile;
mod shown;
mod status;
mod strata;
mod wrap;

use std::{
    env,
    ffi::OsString,
    io::{self, Read as _},
    path::Path,
    process::ExitCode,
};

use jarvis_settings::{folders::Folders, parse};
use serde_json::{Value, json};

const NAME: &str = "jarvis-ctl";
/// Raised when what this program answers Python changes its form.
const PROTOCOL: u32 = 1;

fn main() -> ExitCode {
    jarvis_program::quiet_panics(NAME);
    let args: Vec<OsString> = env::args_os().skip(1).collect();
    if let [first, environment, words @ ..] = &args[..]
        && first == "command"
    {
        return door::open(Path::new(environment), words);
    }
    if args == ["settings", "check"] {
        return check_settings();
    }
    if args == ["--version"] {
        let (version, sources) = (env!("CARGO_PKG_VERSION"), env!("JARVIS_SOURCES"));
        let done = jarvis_program::begin(NAME, version, PROTOCOL, sources);
        return done.unwrap_or_default();
    }
    eprintln!("People run `jarvisctl`. {NAME} is a part of it, for Jarvis itself.");
    ExitCode::from(2)
}

/// Reads a settings file from the standard input and says what it holds.
fn check_settings() -> ExitCode {
    let mut text = String::new();
    if io::stdin().read_to_string(&mut text).is_err() {
        return jarvis_program::failed("the settings are not text");
    }
    let Some(folders) = Folders::of_user() else {
        return jarvis_program::failed("no home folder");
    };
    println!("{}", checked(&text, &folders));
    ExitCode::SUCCESS
}

/// The settings a file gives, or why it is refused and which keys are wrong.
fn checked(text: &str, folders: &Folders) -> Value {
    match parse(text, folders) {
        Ok(read) => json!({
            "values": read.values,
            "found": read.migration.found,
            "notes": read.migration.notes,
        }),
        Err(refused) => json!({"refused": refused.said, "keys": refused.keys}),
    }
}
