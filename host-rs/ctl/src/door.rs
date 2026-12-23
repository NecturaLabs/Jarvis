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
    path::{Path, PathBuf},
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
    archive, control, forget, help, journal,
    line::{Asked, LINE},
    logs, memory, overview, shown,
    status::{self, Settings},
};

/// Python in its environment.
const PYTHON: &str = "bin/python";

/// Runs the command, or becomes the Python that does.
pub fn open(environment: &Path, words: &[OsString]) -> ExitCode {
    if let Some(answer) = tried(|| answer(environment, words)) {
        return answer.given();
    }
    let python = environment.join(PYTHON);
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

/// The answer of `work`. What goes wrong in it is no reason to leave a command undone: Python does
/// it then.
fn tried(work: impl FnOnce() -> Option<Answer>) -> Option<Answer> {
    const { assert!(cfg!(panic = "unwind"), "a panic must not end the program") }
    panic::catch_unwind(panic::AssertUnwindSafe(work)).unwrap_or_default()
}

/// How this program answers a command.
pub enum Answer {
    /// What it prints, and how it ends.
    Said(String, u8),
    /// It says something for as long as someone listens. Once that began, Python cannot take over.
    Goes(Box<dyn FnOnce() -> ExitCode>),
}

impl Answer {
    fn given(self) -> ExitCode {
        match self {
            Self::Said(said, code) => match io::stdout().write_all(said.as_bytes()) {
                Ok(()) => ExitCode::from(code),
                Err(_) => ExitCode::FAILURE,
            },
            Self::Goes(on) => on(),
        }
    }
}

/// What this program does for a command, or `None` for Python to do it.
fn answer(environment: &Path, words: &[OsString]) -> Option<Answer> {
    let words: Option<Vec<_>> = words.iter().map(|word| word.to_str()).collect();
    let words = words?;
    let wanted = env::var_os("JARVIS_AGENT_FORMAT").is_some_and(|wanted| !wanted.is_empty());
    let said = match page(environment, &words) {
        Some(_) if wanted => return None, // Python writes this one as JSON
        Some(page) => page,
        None if words.is_empty() => {
            let says = !wanted && current(environment);
            return says.then(|| {
                let Settings { values, notes } = status::settings()?;
                let answer = overview::answer(&values, &state()?, &environment.join(PYTHON))?;
                Some(noted(notes, answer, false))
            })?;
        }
        None => {
            let asked = Asked::read(&words)?;
            let knows = matches!(
                asked.command,
                "logs"
                    | "status"
                    | "speed"
                    | "pc-audio"
                    | "wake"
                    | "pause"
                    | "resume"
                    | "hush"
                    | "archive"
                    | "forget"
                    | "memory"
                    | "unload"
            ) && current(environment);
            return knows.then(|| command(&asked, wanted, &environment.join(PYTHON)))?;
        }
    };
    current(environment).then_some(Answer::Said(said, 0))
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

/// Where Jarvis keeps what it knows. `None` for the sandbox: it has folders of its own, which are
/// checked before a command uses them.
fn state() -> Option<PathBuf> {
    let state = Folders::of_user()?.state.join("jarvis-host");
    let profile = fs::read_to_string(state.join("profile"));
    let sandbox = profile.is_ok_and(|chosen| chosen.trim() != "live");
    (!sandbox).then_some(state)
}

/// What a command answers.
fn command(asked: &Asked, wanted: bool, python: &Path) -> Option<Answer> {
    let agent = asked.agent || (wanted && says_yes(&env::var("JARVIS_AGENT_FORMAT").ok()?)?);
    let state = state()?;
    match asked.command {
        // For an agent, these two have no end and so no answer.
        "logs" if asked.is_bare() && !agent => {
            let Settings { values, notes } = status::settings()?;
            let answer = Answer::Goes(journal::follow(&values)?);
            Some(noted(notes, answer, agent))
        }
        "logs" if asked.has("--follow") && !agent => {
            Some(Answer::Goes(logs::follow(state.join("logs"), asked)?))
        }
        "logs" if !asked.is_bare() && !asked.has("--follow") => {
            let records = logs::read(&state.join("logs"), asked)?;
            let said = if agent {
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
            };
            Some(Answer::Said(said, 0))
        }
        "pause" | "resume" | "hush" if asked.is_bare() => {
            Some(control::answer(asked.command, agent))
        }
        "unload" if asked.is_bare() => {
            let settings = status::settings()?;
            let answer = control::unload(agent, &settings, python)?;
            Some(noted(settings.notes, answer, agent))
        }
        "speed" | "pc-audio" | "wake" if asked.is_bare() => {
            let settings = status::settings()?;
            let answer = Answer::Said(shown::answer(asked.command, agent, &settings, &state)?, 0);
            Some(noted(settings.notes, answer, agent))
        }
        "archive" => archive::answer(asked, agent, &state).map(|said| Answer::Said(said, 0)),
        "forget" if asked.has("--everything") && !agent => forget::answer(&state, python),
        "memory" => memory::answer(asked, agent, &state),
        "status" => {
            let settings = status::settings()?;
            let (said, code) = status::answer(asked, agent, &settings, python)?;
            let answer = Answer::Said(said, code);
            Some(noted(settings.notes, answer, agent))
        }
        _ => None,
    }
}

/// The answer, with something about the settings said as an error before it. An agent finds that in
/// the answer itself.
fn noted(notes: Vec<String>, answer: Answer, agent: bool) -> Answer {
    if agent || notes.is_empty() {
        return answer;
    }
    Answer::Goes(Box::new(move || {
        for note in notes {
            // The command is done all the same when no one can hear it.
            let _ = writeln!(io::stderr(), "{note}");
        }
        answer.given()
    }))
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_does_what_a_panic_left_undone() {
        assert!(tried(|| panic!("a fault in this program")).is_none());
        assert!(tried(|| Some(Answer::Said("done".into(), 0))).is_some());
    }
}
