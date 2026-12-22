//! `jarvisctl` as people and units start it: `jarvis-ctl command <environment> <words…>`.
//!
//! The environment is the folder of Python that belongs to the checkout. What this program does not
//! do itself, or not in this way, Python does in its place: this process becomes Python's, so its
//! ID, its signals and its exit code are the command's.

use std::{
    env,
    ffi::OsString,
    fs,
    io::{self, Write as _},
    os::unix::process::CommandExt as _,
    panic,
    path::Path,
    process::{Command, ExitCode},
};

use jarvis_program::build::{HOST, digest};

use crate::{help, line::LINE};

/// Runs the command, or becomes the Python that does.
pub fn open(environment: &Path, words: &[OsString]) -> ExitCode {
    let own = || answer(environment, words);
    // What goes wrong in here is no reason to leave a command undone.
    if let Ok(Some(said)) = panic::catch_unwind(panic::AssertUnwindSafe(own)) {
        return match io::stdout().write_all(said.as_bytes()) {
            Ok(()) => ExitCode::SUCCESS,
            Err(_) => ExitCode::FAILURE,
        };
    }
    let python = environment.join("bin/python");
    // `-P`: the folder a command is run in holds none of Jarvis's code.
    let failed = Command::new(&python)
        .args(["-P", "-m", "jarvis_host.cli"])
        .args(words)
        .exec();
    eprintln!(
        "jarvisctl: {} cannot be started: {failed}",
        python.display()
    );
    ExitCode::from(127)
}

/// What this program prints for a command, or `None` for Python to answer.
fn answer(environment: &Path, words: &[OsString]) -> Option<String> {
    // Python writes this answer as JSON.
    if env::var_os("JARVIS_AGENT_FORMAT").is_some() {
        return None;
    }
    let words: Option<Vec<_>> = words.iter().map(|word| word.to_str()).collect();
    let words = words?;
    let (last, before) = words.split_last()?;
    let page = matches!(*last, "-h" | "--help");
    let said = match before {
        [] if *last == "--version" => version(environment)?,
        [] if page || *last == "help" => help::all(help::columns()),
        [name] if page => help::of_command(name, LINE.command(name)?, help::columns()),
        [name, action] if page => {
            let of = LINE.command(name)?.action(action)?;
            help::of_action(&format!("{name} {action}"), of, help::columns())
        }
        _ => return None,
    };
    current(environment).then_some(said)
}

/// Whether this program was built from the sources the checkout has now. An older one would answer
/// for another version.
fn current(environment: &Path) -> bool {
    let checkout = environment.parent();
    let now = checkout.map(|checkout| digest(checkout, &HOST));
    matches!(now, Some(Ok(now)) if now == env!("JARVIS_SOURCES"))
}

/// The line of `--version`, with the version that Python has installed.
fn version(environment: &Path) -> Option<String> {
    let mut found = None;
    for python in fs::read_dir(environment.join("lib")).ok()? {
        let packages = python.ok()?.path().join("site-packages");
        for package in fs::read_dir(packages).ok()? {
            let name = package.ok()?.file_name();
            let version = name
                .to_str()
                .and_then(|name| name.strip_prefix("jarvis-")?.strip_suffix(".dist-info"));
            if let Some(version) = version
                && found.replace(format!("jarvisctl {version}\n")).is_some()
            {
                return None;
            }
        }
    }
    found
}
