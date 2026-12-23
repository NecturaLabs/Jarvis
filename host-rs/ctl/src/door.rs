//! `jarvisctl` as people and units start it: `jarvis-ctl command <environment> <words…>`.
//!
//! The environment is the folder of Python that belongs to the checkout. What this program does not
//! do itself, or not in this way, Python does in its place: this process becomes Python's, so its
//! ID, its signals and its exit code are the command's.

use std::{
    env,
    ffi::{OsStr, OsString},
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
use jarvis_services::{Place, unfinished};
use serde_json::{Map, Value, json};

use crate::{
    agent, archive, ask,
    change::{self, Call},
    control, doctor, forget, help, journal, lifecycle,
    line::{Asked, LINE, is_agent},
    logs, memory, migrate, overview, setup, shown, spotify,
    status::{self, Settings},
    switch, tools, update, webchat,
};

/// Python in its environment.
pub const PYTHON: &str = "bin/python";
/// The exit code of a command that is refused.
const REFUSED: u8 = 2;

/// Runs the command, or becomes the Python that does.
pub fn open(environment: &Path, words: &[OsString]) -> ExitCode {
    jarvis_program::log::plain();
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
    let agent = words.iter().any(|word| is_agent(word))
        || env::var_os("JARVIS_AGENT_FORMAT").map_or(Some(false), |wanted| says_yes(&wanted))?;
    let own: Vec<_> = words
        .iter()
        .copied()
        .filter(|word| !is_agent(word))
        .collect();
    // An action has no option for an agent. Python says what one before its `--help` means there.
    let is_the_actions = own.len() == 3
        && words
            .windows(2)
            .any(|two| is_agent(two[0]) && two[1] == own[2]);
    if let Some(words) = ask::given(&own) {
        let does = ask::is_wanted() && current(environment);
        return does.then(|| ask::answer(words, agent, environment))?;
    }
    let page = page(environment, &own).filter(|_| !is_the_actions);
    if let Some(page) = page {
        let name = own.iter().find(|word| LINE.command(word).is_some());
        let name = name.map_or(Value::Null, |name| (*name).into());
        let said = match agent {
            true => agent::lines(name, &page, &[], 0),
            false => page,
        };
        return current(environment).then_some(Answer::Said(said, 0));
    }
    let python = &environment.join(PYTHON);
    // An agent that names no command asks for the status.
    let asked = match (&*own, agent) {
        ([], false) => return current(environment).then(|| all(python))?,
        ([], true) => Asked::read(&["status"])?,
        _ => Asked::read(&words)?,
    };
    let knows = matches!(
        asked.command,
        "logs"
            | "status"
            | "speed"
            | "voice"
            | "language"
            | "tools"
            | "pc-audio"
            | "wake"
            | "plugins"
            | "pause"
            | "resume"
            | "hush"
            | "archive"
            | "forget"
            | "memory"
            | "unload"
            | "doctor"
            | "profile"
            | "spotify-login"
            | "webchat"
            | "start"
            | "stop"
            | "restart"
            | "migrate-paths"
            | "uninstall"
            | "update"
    ) || LINE.live_only.has(asked.command)
        || (agent && LINE.interactive.has(asked.command));
    let is_right = || {
        current(environment)
            || (asked.command == "doctor" && !doctor::has_python(python))
            || (matches!(asked.command, "doctor" | "update") && was_cut_short(python))
    };
    if !(knows && is_right()) {
        return None;
    }
    match &*words {
        ["webchat", "serve", options @ ..] => webchat::serve(&asked, options, environment),
        _ => command(&asked, agent, python),
    }
}

/// The overview, which is the answer without a command.
fn all(python: &Path) -> Option<Answer> {
    let place = &Place::chosen(python)?;
    let Settings { values, notes } = status::settings(place)?;
    let answer = overview::answer(&values, place)?;
    Some(noted(notes, answer, false))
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

/// What a command answers.
fn command(asked: &Asked, agent: bool, python: &Path) -> Option<Answer> {
    let place = &Place::chosen(python)?;
    let state = Path::new(&place.state);
    let reads_records = asked.command == "logs" && !asked.is_bare() && !asked.has("--follow");
    match asked.command {
        name if agent && LINE.interactive.has(name) && !reads_records => {
            let said = LINE.interactive.said(name);
            let said = agent::told(name, Map::new(), &[said], REFUSED);
            let is_right = asked.is_plain() || webchat::does(asked);
            is_right.then_some(Answer::Said(said, REFUSED))
        }
        name if place.sandbox && LINE.live_only.has(name) => {
            Some(live_only(LINE.live_only.said(name), name, agent))
        }
        "logs" if reads_records => records(asked, agent, state),
        "logs" if asked.is_bare() => {
            let Settings { values, notes } = status::settings(place)?;
            let answer = Answer::Goes(journal::follow(&values)?);
            Some(noted(notes, answer, agent))
        }
        "logs" => Some(Answer::Goes(logs::follow(
            state.join(jarvis_logs::FOLDER),
            asked,
        )?)),
        "pause" | "resume" | "hush" if asked.is_bare() => {
            Some(control::answer(asked.command, agent))
        }
        "unload" if asked.is_bare() => {
            let settings = status::settings(place)?;
            let answer = control::unload(agent, &settings, place)?;
            Some(noted(settings.notes, answer, agent))
        }
        "tools" => tools::answer(asked, agent, status::settings(place)?, place),
        name @ ("speed" | "voice" | "language" | "pc-audio" | "wake" | "plugins") => {
            let settings = status::settings(place)?;
            let only_shows =
                name != "plugins" && (asked.is_bare() || asked.value("action") == Some("list"));
            let answer = match only_shows {
                true => Answer::Said(shown::answer(name, agent, &settings, place)?, 0),
                false => change::answer(asked, agent, &settings, place)?,
            };
            Some(noted(settings.notes, answer, agent))
        }
        "model" => {
            let settings = status::settings(place)?;
            let answer = switch::model(asked, agent, &settings, place)?;
            Some(noted(settings.notes, answer, agent))
        }
        "profile" => switch::profile(asked, agent, place),
        // The sandbox's settings say nothing of the server that both profiles share.
        "start" | "stop" | "restart" => {
            let settings = match place.sandbox {
                true => Settings::none(),
                false => status::settings(place)?,
            };
            let call = Call::new(asked, agent, &settings.notes, place)?;
            let answer = lifecycle::answer(call, asked, &settings.values)?;
            Some(noted(settings.notes, answer, agent))
        }
        "setup" | "uninstall" | "update" => {
            let settings = status::settings(place)?;
            let call = Call::new(asked, agent, &settings.notes, place)?;
            let answer = match asked.command {
                "setup" => setup::answer(call, asked)?,
                "update" => update::answer(call, asked),
                _ => setup::uninstall(call, asked),
            };
            Some(noted(settings.notes, answer, agent))
        }
        "migrate-paths" => {
            let call = Call::new(asked, agent, &[], place)?;
            migrate::answer(call, asked)
        }
        "archive" => archive::answer(asked, agent, state).map(|said| Answer::Said(said, 0)),
        "forget" if asked.has("--everything") => forget::answer(place),
        "doctor" => doctor::answer(asked, agent, place.clone()),
        "memory" => memory::answer(asked, agent, place),
        "webchat" => webchat::answer(asked, place),
        "spotify-login" => {
            let settings = status::settings(place)?;
            let answer = spotify::answer(asked, &settings, place, python)?;
            Some(noted(settings.notes, answer, agent))
        }
        "status" => {
            let settings = status::settings(place)?;
            let (said, code) = status::answer(asked, agent, &settings, place)?;
            let answer = Answer::Said(said, code);
            Some(noted(settings.notes, answer, agent))
        }
        _ => None,
    }
}

/// The records of the log files.
fn records(asked: &Asked, agent: bool, state: &Path) -> Option<Answer> {
    let records = logs::read(&state.join(jarvis_logs::FOLDER), asked)?;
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

/// Says that a command is not for the sandbox.
fn live_only(said: String, name: &str, agent: bool) -> Answer {
    if agent {
        return Answer::Said(agent::lines(name, "", &[said], REFUSED), REFUSED);
    }
    Answer::Goes(Box::new(move || {
        let _ = writeln!(io::stderr(), "{said}");
        ExitCode::from(REFUSED)
    }))
}

/// The answer, with something about the settings said as an error before it. An agent finds that in
/// the answer itself.
pub fn noted(notes: Vec<String>, answer: Answer, agent: bool) -> Answer {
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
fn says_yes(wanted: &OsStr) -> Option<bool> {
    const ON: [&str; 4] = CHOICES.at("agent_format_on").list();
    let wanted = wanted.to_str()?;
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

/// Whether an update was cut short. The checkout may be of the new version then and all else of the
/// one before, Python's packages too. This program does the rest of that update, as it had begun.
fn was_cut_short(python: &Path) -> bool {
    Place::chosen(python).is_some_and(|place| unfinished::is_left(&place))
}

/// The line of `--version`, with the version that Python has installed.
fn version(environment: &Path) -> Option<String> {
    installed(environment).map(|version| format!("jarvisctl {version}\n"))
}

/// The version of Jarvis in an environment. `None` when there is not just one.
pub fn installed(environment: &Path) -> Option<String> {
    let mut found = None;
    for python in fs::read_dir(environment.join("lib")).ok()? {
        let packages = python.ok()?.path().join("site-packages");
        for package in fs::read_dir(packages).ok()? {
            let name = package.ok()?.file_name();
            let version = name
                .to_str()
                .and_then(|name| name.strip_prefix("jarvis-")?.strip_suffix(".dist-info"));
            if let Some(version) = version
                && found.replace(version.to_owned()).is_some()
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
