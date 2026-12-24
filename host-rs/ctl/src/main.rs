//! The program behind `jarvisctl`. It answers each line (`door`).
//! For Python it also reads the settings (`jarvis_host/settingscheck.py`).

mod agent;
mod archive;
mod ask;
mod change;
mod control;
mod doctor;
mod door;
mod finish;
mod forget;
mod help;
mod journal;
mod lifecycle;
mod logs;
mod memory;
mod migrate;
mod overview;
mod pace;
mod performance;
mod plugins;
mod private;
mod server;
mod setup;
mod shown;
mod spotify;
mod status;
mod switch;
mod tools;
mod update;
mod webchat;
mod wrap;

use std::{
    env,
    ffi::OsString,
    io::{self, Read as _},
    path::Path,
    process::ExitCode,
};

use jarvis_line as line;
use jarvis_services::Place;
use jarvis_settings::{folders::Folders, parse};
use serde_json::{Value, json};

const NAME: &str = "jarvis-ctl";
/// Raised when what this program answers Python changes its form.
const PROTOCOL: u32 = 1;

fn main() -> ExitCode {
    // The tools of a request start this program for a part of their work.
    if let Some(done) = jarvis_toolbox::helped() {
        return done;
    }
    jarvis_program::quiet_panics(NAME);
    let args: Vec<OsString> = env::args_os().skip(1).collect();
    if let [first, environment, words @ ..] = &args[..]
        && first == "command"
    {
        return door::open(Path::new(environment), words);
    }
    if let [first, environment, words @ ..] = &args[..]
        && first == "finish"
    {
        return finish::answer(Path::new(environment), words);
    }
    if args == ["settings", "check"] {
        return check_settings();
    }
    if let [first, environment] = &args[..]
        && first == "repair"
    {
        return repair(Path::new(environment));
    }
    if args == ["--version"] {
        let (version, sources) = (env!("CARGO_PKG_VERSION"), env!("JARVIS_SOURCES"));
        let done = jarvis_program::begin(NAME, version, PROTOCOL, sources);
        return done.unwrap_or_default();
    }
    eprintln!("People run `jarvisctl`. {NAME} is a part of it, for Jarvis itself.");
    ExitCode::from(2)
}

/// Gets the programs of the checkout that this environment of Python belongs to. `install.sh
/// --programs` asks the build before a damaged one. An older one ends with 2, as for any other word.
fn repair(environment: &Path) -> ExitCode {
    let folders = Folders::of_user();
    let place = folders.and_then(|of| Place::new(&of, false, &environment.join("bin/python")));
    let (Some(place), Some(checkout)) = (place, environment.parent()) else {
        return jarvis_program::failed("no home folder");
    };
    let code = jarvis_services::update::repair(&place, checkout);
    u8::try_from(code).map_or(ExitCode::FAILURE, ExitCode::from)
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
