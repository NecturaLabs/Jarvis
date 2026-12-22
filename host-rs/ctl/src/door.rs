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

use jarvis_contracts::CHOICES;
use jarvis_program::{
    build::{HOST, digest},
    pyjson,
};
use jarvis_settings::folders::Folders;
use serde_json::{Value, json};

use crate::{
    help,
    line::{Asked, LINE},
    logs, status,
};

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
    let words: Option<Vec<_>> = words.iter().map(|word| word.to_str()).collect();
    let words = words?;
    let wanted = env::var_os("JARVIS_AGENT_FORMAT").is_some_and(|wanted| !wanted.is_empty());
    let said = match page(environment, &words) {
        Some(_) if wanted => return None, // Python writes this one as JSON
        Some(page) => page,
        None => command(&Asked::read(&words)?, wanted)?,
    };
    current(environment).then_some(said)
}

/// A help page or the version.
fn page(environment: &Path, words: &[&str]) -> Option<String> {
    let (last, before) = words.split_last()?;
    let page = matches!(*last, "-h" | "--help");
    match before {
        [] if *last == "--version" => version(environment),
        [] if page || *last == "help" => Some(help::all(help::columns())),
        [name] if page => {
            let command = LINE.command(name)?;
            Some(help::of_command(name, command, help::columns()))
        }
        [name, action] if page => {
            let of = LINE.command(name)?.action(action)?;
            Some(help::of_action(
                &format!("{name} {action}"),
                of,
                help::columns(),
            ))
        }
        _ => None,
    }
}

/// What a command that only reads answers.
fn command(asked: &Asked, wanted: bool) -> Option<String> {
    let agent = asked.agent || (wanted && says_yes(&env::var("JARVIS_AGENT_FORMAT").ok()?)?);
    let state = Folders::of_user()?.state.join("jarvis-host");
    // The sandbox has folders of its own, which are checked before a command uses them.
    if fs::read_to_string(state.join("profile")).is_ok_and(|chosen| chosen.trim() != "live") {
        return None;
    }
    match asked.command {
        "logs" if !asked.is_bare() && !asked.has("--follow") => {
            let records = logs::read(&state.join("logs"), asked)?;
            Some(if agent {
                let count = records.len();
                let records: Vec<_> = records.into_iter().map(Value::Object).collect();
                let whole = json!({"command": "logs", "count": count, "records": records,
                    "ok": true, "exit": 0});
                pyjson::dumps_letters(&whole) + "\n"
            } else if records.is_empty() {
                "no log records match\n".into()
            } else {
                records
                    .iter()
                    .map(|record| logs::shown(record) + "\n")
                    .collect()
            })
        }
        "status" => status::answer(asked, agent),
        _ => None,
    }
}

/// Whether the variable for the agent format asks for it. `None` when Python has to say.
fn says_yes(wanted: &str) -> Option<bool> {
    const ON: [&str; 4] = CHOICES.at("agent_format_on").list();
    let wanted = wanted
        .trim()
        .is_ascii()
        .then(|| wanted.trim().to_ascii_lowercase())?;
    Some(ON.contains(&wanted.as_str()))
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
