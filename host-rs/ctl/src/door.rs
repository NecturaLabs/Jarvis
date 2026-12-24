//! `jarvisctl` as people and units start it: `jarvis-ctl command <environment> <words…>`.
//!
//! The environment is the folder of Python that belongs to the checkout. This program answers every
//! line, and says why when it cannot. Only what is still written in Python it hands on: this process
//! becomes Python's then, so its ID, its signals and its exit code are the command's.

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
use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_program::{
    build::{HOST, digest},
    pyjson,
};
use jarvis_services::{Place, profiles, setup::quoted, unfinished};
use serde_json::{Map, Value, json};

use crate::{
    agent, archive, ask,
    change::{self, Call},
    control, doctor, forget, help, journal, lifecycle,
    line::{self, Asked, LINE, Read, Wrong, filled, is_agent},
    logs, memory, migrate, overview, setup, shown, spotify,
    status::{self, Settings},
    switch, tools, update, webchat,
};

/// Python in its environment.
pub const PYTHON: &str = "bin/python";
/// The exit code of a command that is refused.
pub const REFUSED: u8 = 2;
/// The exit code when the program for a command is not there or not the right one. The script in
/// front of this one ends so, too.
const NO_PROGRAM: u8 = 127;
/// The services that are written in Python still: the voice, and what lends it its speech models.
const SERVICES: [&str; 2] = ["run", "speech"];
/// What else is, with the arguments for it by name, and the speech models.
const SPOKEN: [&str; 2] = ["say", "speech-test"];

/// Runs the command, or becomes the Python that does.
pub fn open(environment: &Path, words: &[OsString]) -> ExitCode {
    jarvis_program::log::plain();
    let agent = is_for_agent(words);
    ended(agent, || {
        answer(environment, words, agent)
            .unwrap_or_else(|why| why.answer(None, agent, &[]))
            .given()
    })
}

/// Does `work`. A fault of this program is said as one.
fn ended(agent: bool, work: impl FnOnce() -> ExitCode) -> ExitCode {
    const { assert!(cfg!(panic = "unwind"), "a panic must not end the program") }
    let done = panic::catch_unwind(panic::AssertUnwindSafe(work));
    done.unwrap_or_else(|_| Undone::fault().answer(None, agent, &[]).given())
}

/// A sentence of `jarvisctl` about itself.
fn said(name: &str, about: &[(&str, &str)]) -> String {
    filled(&LINE.said[name], about)
}

/// How this program answers a command.
pub enum Answer {
    /// What it prints, and how it ends.
    Said(String, u8),
    /// It acts, or says something for as long as someone listens.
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

/// Why nothing was done: what people read as an error, and the exit code.
#[derive(Debug)]
pub struct Undone {
    pub why: String,
    pub code: u8,
}

/// The answer, or why there is none.
pub type Done<T = Answer> = Result<T, Undone>;

impl Undone {
    pub fn new(why: &str, code: u8) -> Self {
        Self {
            why: why.to_owned(),
            code,
        }
    }

    /// For something that was asked for and cannot be, in a sentence without its beginning.
    pub fn wrong(why: &str) -> Self {
        Self::new(&shown::said("error", &[("why", why)]), REFUSED)
    }

    /// For something that did not work.
    pub fn failed(why: &str) -> Self {
        Self::new(&shown::said("error", &[("why", why)]), 1)
    }

    /// For what cannot be, unless this program itself is wrong.
    pub fn fault() -> Self {
        Self::new(&said("fault", &[]), 1)
    }

    /// The answer of a command that was not done. `notes` were said of the settings.
    fn answer(self, command: Option<&str>, agent: bool, notes: &[String]) -> Answer {
        let Self { why, code } = self;
        if agent {
            let errors: Vec<_> = notes.iter().cloned().chain([why]).collect();
            return Answer::Said(agent::failed(command, &errors, code), code);
        }
        Answer::Goes(Box::new(move || {
            let _ = writeln!(io::stderr(), "{}", why.trim_end());
            ExitCode::from(code)
        }))
    }
}

/// Whether the answer is for an agent.
fn is_for_agent(words: &[OsString]) -> bool {
    let asks = |word: &OsString| word.to_str().is_some_and(is_agent);
    words.iter().any(asks) || env::var_os("JARVIS_AGENT_FORMAT").is_some_and(|on| says_yes(&on))
}

/// What this program does for a line.
fn answer(environment: &Path, words: &[OsString], agent: bool) -> Done {
    let texts: Option<Vec<_>> = words.iter().map(|word| word.to_str()).collect();
    let texts = texts.ok_or_else(|| Undone::new(&said("no_text", &[]), REFUSED))?;
    let read = line::read(&texts);
    let python = &environment.join(PYTHON);
    let asked = match read {
        // Neither does the voice, nor Jarvis Web, end because its programs are behind: Python says so.
        Ok(Read::Command(asked)) if SERVICES.contains(&asked.command) => {
            return Ok(match agent {
                true => interactive(asked.command),
                false => of_python(python, [asked.command]),
            });
        }
        Ok(Read::Command(asked)) if matches!(asked.command, "doctor" | "update") => asked,
        Ok(Read::Command(asked)) if !agent && serves(&asked) && !is_current(environment) => {
            return Ok(served_by_python(python, &asked));
        }
        // An older program would answer for another version.
        _ if !is_current(environment) => return Err(another(environment, python)),
        Err(Wrong { at, why }) => return Ok(misread(&texts, &at, &why, agent)),
        Ok(Read::Command(asked)) if SPOKEN.contains(&asked.command) => {
            if agent && LINE.interactive.has(asked.command) {
                return Ok(interactive(asked.command));
            }
            let mut given = asked.by_name();
            given.insert("agent".into(), agent.into());
            let given = Value::Object(given).to_string();
            return Ok(of_python(python, [asked.command, &given]));
        }
        Ok(Read::Command(asked)) => asked,
        Ok(Read::Page(of)) => return Ok(told(&texts, help::page(&of, help::columns()), agent)),
        Ok(Read::Version) => {
            let version = installed(environment);
            let version = version.ok_or_else(|| Undone::new(&said("no_version", &[]), 1))?;
            return Ok(told(&texts, format!("jarvisctl {version}\n"), agent));
        }
        Ok(Read::Print(prompt)) => {
            // An agent gets no answer from either.
            let own = (agent || ask::is_wanted()).then(|| ask::answer(&prompt, agent, environment));
            return Ok(own
                .flatten()
                .unwrap_or_else(|| of_python(python, ["-p", &prompt])));
        }
        // An agent that names no command asks for the status.
        Ok(Read::Nothing) if agent => Asked::bare("status"),
        Ok(Read::Nothing) => {
            let place = entered(python)?;
            let Settings { values, notes } = status::settings(&place)?;
            return Ok(noted(notes, overview::answer(&values, &place), false));
        }
    };
    let name = asked.command;
    let place = entered(python)?;
    let mut notes = Vec::new();
    let done = match &*texts {
        ["webchat", "serve", options @ ..] if !agent => {
            webchat::serve(options, environment, &place)
                .map(|answer| answer.unwrap_or_else(|| served_by_python(python, &asked)))
        }
        _ => command(&asked, agent, &place, &mut notes),
    };
    Ok(match done {
        Ok(answer) => noted(notes, answer, agent),
        Err(why) => {
            let undone = why.answer(Some(name), agent, &notes);
            noted(notes, undone, agent)
        }
    })
}

/// Whether a line starts Jarvis Web.
fn serves(asked: &Asked) -> bool {
    asked.command == "webchat" && asked.action == Some("serve")
}

/// Has Python be Jarvis Web, with the options that were given.
fn served_by_python(python: &Path, asked: &Asked) -> Answer {
    let words = ["webchat", "serve"].map(str::to_owned);
    of_python(python, words.into_iter().chain(asked.in_full()))
}

/// Has Python answer (`jarvis_host/cli/__main__.py`).
fn of_python(python: &Path, words: impl IntoIterator<Item: AsRef<OsStr>>) -> Answer {
    // `-P`: the folder a command is run in holds none of Jarvis's code.
    let mut command = Command::new(python);
    command.args(["-P", "-m", "jarvis_host.cli"]).args(words);
    let python = python.display().to_string();
    Answer::Goes(Box::new(move || {
        let why = command.exec().to_string();
        let about = [("program", &*python), ("why", &why)];
        let _ = writeln!(io::stderr(), "{}", said("not_started", &about));
        ExitCode::from(NO_PROGRAM)
    }))
}

/// The place of the profile the user chose. A sandbox that leads elsewhere is left, which is said.
fn entered(python: &Path) -> Done<Place> {
    let mut audit = |state: &Path, event: &Value| {
        let rules = Rules::default();
        // The command is done all the same.
        let _ = (AuditLog { state, rules }).record(event);
    };
    let entered = profiles::enter(python, &mut audit);
    let (place, left) = entered.map_err(|why| {
        let why = said("no_place", &[("why", &why)]);
        Undone::new(&why, 1)
    })?;
    if let Some(left) = left {
        // Before the answer, also of an agent: it is about the profile and not the command.
        let _ = writeln!(io::stderr(), "{}", said("left", &[("why", &left)]));
    }
    Ok(place)
}

/// Why a program of other sources than the checkout's does nothing.
fn another(environment: &Path, python: &Path) -> Undone {
    let is_left = Place::chosen(python).is_some_and(|place| unfinished::is_left(&place));
    if is_left {
        return Undone::new(&said("cut_short", &[]), NO_PROGRAM);
    }
    let installer = environment.parent().unwrap_or(environment);
    let installer = quoted(&installer.join("install.sh").display().to_string());
    let why = said("another", &[("installer", &installer)]);
    Undone::new(&why, NO_PROGRAM)
}

/// Says what is wrong with a line, after how it is written.
fn misread(words: &[&str], at: &[&str], why: &str, agent: bool) -> Answer {
    let name = ["jarvisctl"].iter().chain(at).copied();
    let name = name.collect::<Vec<_>>().join(" ");
    let why = said("misread", &[("name", &name), ("why", why)]);
    let why = help::usage(at, help::columns()) + &why;
    if agent {
        return Answer::Said(agent::lines(named(words), "", &[why], REFUSED), REFUSED);
    }
    Undone::new(&why, REFUSED).answer(None, false, &[])
}

/// A page, or the version.
fn told(words: &[&str], page: String, agent: bool) -> Answer {
    let said = match agent {
        true => agent::lines(named(words), &page, &[], 0),
        false => page,
    };
    Answer::Said(said, 0)
}

/// The first word that is a command.
fn named(words: &[&str]) -> Value {
    let name = words.iter().find(|word| LINE.command(word).is_some());
    name.map_or(Value::Null, |name| (*name).into())
}

/// Says that a command has no answer for an agent.
fn interactive(name: &str) -> Answer {
    let said = LINE.interactive.said(name);
    let said = agent::told(name, Map::new(), &[said], REFUSED);
    Answer::Said(said, REFUSED)
}

/// What a command answers. `notes` gets what there is to say of the settings.
fn command(asked: &Asked, agent: bool, place: &Place, notes: &mut Vec<String>) -> Done {
    let state = Path::new(&place.state);
    let reads_records = asked.command == "logs" && !asked.is_bare() && !asked.has("--follow");
    let mut settings = || -> Done<Settings> {
        let settings = status::settings(place)?;
        notes.clone_from(&settings.notes);
        Ok(settings)
    };
    match asked.command {
        name if agent && LINE.interactive.has(name) && !reads_records => Ok(interactive(name)),
        name if place.sandbox && LINE.live_only.has(name) => {
            Err(Undone::new(&LINE.live_only.said(name), REFUSED))
        }
        "logs" if reads_records => Ok(records(asked, agent, state)),
        "logs" if asked.is_bare() => Ok(Answer::Goes(journal::follow(&settings()?.values))),
        "logs" => Ok(Answer::Goes(logs::follow(
            state.join(jarvis_logs::FOLDER),
            asked,
        ))),
        "pause" | "resume" | "hush" => Ok(control::answer(asked.command, agent)),
        "unload" => Ok(control::unload(agent, &settings()?, place)),
        "tools" => tools::answer(asked, agent, settings()?, place),
        name @ ("speed" | "voice" | "language" | "pc-audio" | "wake" | "plugins") => {
            let settings = settings()?;
            let only_shows =
                name != "plugins" && (asked.is_bare() || asked.value("action") == Some("list"));
            match only_shows {
                true => Ok(Answer::Said(
                    shown::answer(name, agent, &settings, place)?,
                    0,
                )),
                false => change::answer(asked, agent, &settings, place),
            }
        }
        "model" => switch::model(asked, agent, &settings()?, place),
        "profile" => Ok(switch::profile(asked, agent, place)),
        // What they do with settings that are refused is their own matter. The sandbox's say nothing
        // of the server that both profiles share.
        "start" | "stop" | "restart" => {
            let settings = match place.sandbox {
                true => Settings::none(),
                false => settings().unwrap_or_else(|_| Settings::none()),
            };
            let call = Call::new(asked, agent, &settings.notes, place);
            Ok(lifecycle::answer(call, asked, &settings.values))
        }
        "setup" => {
            let settings = settings()?;
            let call = Call::new(asked, agent, &settings.notes, place);
            Ok(setup::answer(call, asked))
        }
        // An update says itself that settings are refused, and an uninstall goes on without them.
        "uninstall" | "update" => {
            let settings = settings().unwrap_or_else(|_| Settings::none());
            let call = Call::new(asked, agent, &settings.notes, place);
            Ok(match asked.command {
                "update" => update::answer(call, asked),
                _ => setup::uninstall(call, asked),
            })
        }
        "migrate-paths" => migrate::answer(Call::new(asked, agent, &[], place), asked),
        "archive" => archive::answer(asked, agent, state).map(|said| Answer::Said(said, 0)),
        "forget" => Ok(forget::answer(place)),
        "doctor" => doctor::answer(asked, agent, place.clone()),
        "memory" => memory::answer(asked, agent, place),
        "webchat" => webchat::answer(asked, place),
        "spotify-login" => spotify::answer(asked, &settings()?, place),
        "status" => {
            let (said, code) = status::answer(asked, agent, &settings()?, place);
            Ok(Answer::Said(said, code))
        }
        _ => Err(Undone::fault()),
    }
}

/// The records of the log files.
fn records(asked: &Asked, agent: bool, state: &Path) -> Answer {
    let records = logs::read(&state.join(jarvis_logs::FOLDER), asked);
    let said = if agent {
        let count = records.len();
        let records: Vec<_> = records.into_iter().map(logs::told).collect();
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
    Answer::Said(said, 0)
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

/// Whether the variable for the agent format asks for it.
fn says_yes(wanted: &OsStr) -> bool {
    const ON: [&str; 4] = CHOICES.at("agent_format_on").list();
    let wanted = wanted.to_str().unwrap_or_default().trim();
    ON.contains(&wanted.to_ascii_lowercase().as_str())
}

/// Whether this program was built from the sources the checkout has now.
fn is_current(environment: &Path) -> bool {
    let checkout = environment.parent();
    let now = checkout.map(|checkout| digest(checkout, &HOST));
    matches!(now, Some(Ok(now)) if now == env!("JARVIS_SOURCES"))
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
    fn a_fault_of_this_program_ends_the_command_and_is_no_success() {
        let ended = |work: fn() -> ExitCode| format!("{:?}", ended(false, work));
        assert_eq!(
            ended(|| panic!("a fault")),
            format!("{:?}", ExitCode::from(1))
        );
        assert_eq!(
            ended(|| ExitCode::from(3)),
            format!("{:?}", ExitCode::from(3))
        );
    }
}
