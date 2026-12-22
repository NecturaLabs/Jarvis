//! The program `jarvisctl`. So far it only checks settings for the Python one, which is still the
//! command people run (`jarvis_host/settingscheck.py`).

use std::{
    env,
    io::{self, Read as _},
    process::ExitCode,
};

use jarvis_settings::{folders::Folders, parse};
use serde_json::{Value, json};

/// Raised when what this program answers Python changes its form.
const PROTOCOL: u32 = 1;

fn main() -> ExitCode {
    let args: Vec<_> = env::args().skip(1).collect();
    let args: Vec<_> = args.iter().map(String::as_str).collect();
    if args != ["settings", "check"] {
        let (version, sources) = (env!("CARGO_PKG_VERSION"), env!("JARVIS_SOURCES"));
        if args == ["--version"] {
            let done = jarvis_program::begin("jarvisctl", version, PROTOCOL, sources);
            return done.unwrap_or_default();
        }
        eprintln!("jarvisctl takes `--version`, or `settings check` with a file on its input");
        return ExitCode::from(2);
    }
    jarvis_program::quiet_panics("jarvisctl");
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
