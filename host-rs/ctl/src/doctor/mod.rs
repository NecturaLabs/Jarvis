//! `jarvisctl doctor`: looks at every part of Jarvis and says what is wrong and how to mend it.
//!
//! It starts nothing, loads no model and changes nothing but its own record of digests and what an
//! ended update of the plugins left behind. Every part is looked at beside the others, each with a
//! limit of its own, so that a service, a driver or a drive that hangs costs its limit and no more.
//! What was found is told in Python's order (`cli/doctor.py`).

mod around;
mod children;
mod digests;
mod models;
pub mod programs;
mod python;
mod server;
mod sound;
mod words;

use std::{
    path::{Path, PathBuf},
    process::Command,
    sync::{Arc, LazyLock, mpsc},
    thread,
    time::{Duration, Instant},
};

use jarvis_program::pyjson::is_printable;
use jarvis_services::{Mode, Place, Role, Strata, builds, plugins::Downloads, systemd::Systemd};
use jarvis_settings::{Migration, folders::pure};
use jarvis_system::ran::Ran;
use regex::Regex;
use serde_json::{Map, Value, json};

use crate::{
    agent,
    doctor::{
        digests::Progress,
        words::{Check, KNOWS, Part, say},
    },
    door::{Answer, noted},
    forget::marked,
    journal::is_coloured,
    line::Asked,
};

/// How long most parts may take. Each program that one asks has a shorter limit.
const MOST: Duration = Duration::from_secs(30);
/// For Git, and for Strata to read its feed.
const UPDATES: Duration = Duration::from_secs(120);
/// So long nothing may come of the drive with the model files, however large they are.
const SILENT: Duration = Duration::from_secs(30);

/// How the doctor was asked.
#[derive(Clone, Copy)]
pub struct Wants {
    essential: bool,
    quick: bool,
    wait: bool,
    no_service: bool,
}

/// What every part goes by.
struct Known {
    place: Place,
    values: Map<String, Value>,
    migration: Migration,
    /// The model server's settings in the normal mode.
    strata: Strata,
    home: PathBuf,
    environment: PathBuf,
    checkout: PathBuf,
}

impl Known {
    /// Where a file lies in the user's data folder.
    fn data(&self, name: &str) -> String {
        let folder = self.values["data_dir"].as_str().unwrap_or_default();
        pure(&format!("{folder}/{name}"))
    }

    fn found(&self, program: &str) -> Option<PathBuf> {
        builds::find(program, &self.place)
    }

    fn finds(&self, program: &str) -> bool {
        self.found(program).is_some()
    }

    fn program(&self, name: &str) -> Command {
        let mut command = Command::new(name);
        command.env("PATH", &self.place.search);
        command
    }

    fn unit(&self, name: &str) -> String {
        Systemd { place: &self.place }.state(name)
    }
}

/// A part that is looked at, and until when it is waited for.
struct Looks<T> {
    comes: mpsc::Receiver<T>,
    name: &'static str,
    most: Duration,
    began: Instant,
}

/// Why there is nothing of a part.
enum Gone {
    Slow(Check),
    /// A fault of this program: Python does the command then.
    Broken,
}

/// Looks at a part on a thread of its own. Nobody waits for one that hangs in the kernel.
fn look<T: Send + 'static>(
    known: &Arc<Known>,
    name: &'static str,
    most: Duration,
    does: impl FnOnce(&Known) -> T + Send + 'static,
) -> Looks<T> {
    let (done, comes) = mpsc::channel();
    let known = Arc::clone(known);
    thread::spawn(move || done.send(does(&known)));
    Looks {
        comes,
        name,
        most,
        began: Instant::now(),
    }
}

impl<T> Looks<T> {
    fn told(self) -> Result<T, Gone> {
        let left = self.most.saturating_sub(self.began.elapsed());
        self.comes.recv_timeout(left).map_err(|why| match why {
            mpsc::RecvTimeoutError::Timeout => Gone::Slow(slow(self.name, self.most)),
            mpsc::RecvTimeoutError::Disconnected => Gone::Broken,
        })
    }
}

impl Looks<Part> {
    /// What was found, or a check that says it took too long. `None` for Python.
    fn part(self) -> Option<Part> {
        match self.told() {
            Ok(part) => Some(part),
            Err(Gone::Slow(check)) => Some(check.into()),
            Err(Gone::Broken) => None,
        }
    }
}

fn slow(name: &str, most: Duration) -> Check {
    let seconds = most.as_secs().to_string();
    let about = [("what", &*KNOWS.parts[name]), ("seconds", &seconds)];
    Check::of(false, "slow", "slow_fix", &about)
}

/// What the whole doctor found.
#[derive(Default)]
struct Report {
    found: Part,
    /// The model files that are a release's.
    verified: Vec<String>,
}

/// The answer. `None` for Python.
pub fn answer(asked: &Asked, agent: bool, place: Place) -> Option<Answer> {
    let wants = Wants {
        essential: asked.has("--essential"),
        quick: asked.has("--quick"),
        wait: asked.has("--wait"),
        no_service: asked.has("--no-service"),
    };
    let read = match place.settings() {
        Ok(read) => read,
        Err(why) => return Some(refused(&why.0, agent)),
    };
    let retired = read.migration.retired.iter();
    let errors: Vec<_> = retired.map(|note| format!("config: {note}")).collect();
    let environment = Path::new(&place.python).parent()?.parent()?.to_owned();
    let known = Known {
        strata: Strata::of(&read.values, Mode::Normal),
        values: read.values,
        migration: read.migration,
        home: jarvis_settings::folders::Folders::of_user()?.home,
        checkout: environment.parent()?.to_owned(),
        environment,
        place,
    };
    let children = children::Mine::from_now_on();
    let report = Report::of(&Arc::new(known), wants)?.printable();
    drop(children);
    let code = u8::from(report.found.checks.iter().any(|check| !check.ok));
    if agent {
        let said = agent::told("doctor", report.fields(), &errors, code);
        return Some(Answer::Said(said, code));
    }
    let said = Answer::Said(report.lines(is_coloured()), code);
    Some(noted(errors, said, agent))
}

/// Whether Python's doctor can answer, which is better than one of an older program. It is asked only
/// when this program is not of the checkout's sources.
pub fn has_python(python: &Path) -> bool {
    let mut command = Command::new(python);
    command.args(["-P", "-c", "import jarvis_host.cli.doctor"]);
    Ran::of(&mut command, MOST).is_ok_and(|ran| ran.succeeded())
}

/// Says that the settings cannot be used, and nothing else: every part goes by them.
fn refused(why: &str, agent: bool) -> Answer {
    const REFUSED: u8 = 2;
    let why = format!("jarvis: {why}");
    if agent {
        let said = agent::told("doctor", Map::new(), &[why], REFUSED);
        return Answer::Said(said, REFUSED);
    }
    noted(vec![why], Answer::Said(String::new(), REFUSED), agent)
}

/// `text` as it can be written on a terminal, with a mark in the place of what cannot be shown.
pub fn printable(text: &str) -> String {
    let shown = |letter| match is_printable(letter) {
        true => letter,
        false => char::REPLACEMENT_CHARACTER,
    };
    text.chars().map(shown).collect()
}

impl Report {
    /// Looks at every part at the same time, and puts what they found in order. `None` for Python.
    fn of(known: &Arc<Known>, wants: Wants) -> Option<Self> {
        let role = known.strata.mode;
        let part = |name, does: fn(&Known) -> Part| look(known, name, MOST, does);
        let python = look(known, "wake", python::most(wants) + MOST, move |known| {
            python::ask(known, wants)
        });
        let settings = part("settings", server::settings);
        let model = (role != Role::Remote).then(|| part("model", server::model));
        let private = part("private", around::private_places);
        let programs = look(known, "programs", MOST * 2, programs::all);
        let notes = (role != Role::Remote).then(|| {
            look(known, "memory", MOST, move |known| {
                server::notes(known, wants)
            })
        });
        let only_strata = role == Role::Backend;
        let updates = (!wants.quick).then(|| {
            look(known, "updates", UPDATES, move |known| {
                around::updates(known, only_strata)
            })
        });
        let has_plugins = !only_strata && !wants.quick && Downloads::is_used(&known.values);
        let plugins = has_plugins.then(|| look(known, "plugins", MOST, around::plugins));
        // The parts that a computer with nothing but the model server lacks.
        let client = (role != Role::Backend).then(|| Client::look(known, wants));

        let mut report = Self::default();
        let found = &mut report.found;
        let python = match python.told() {
            Ok(told) => told,
            Err(Gone::Slow(check)) => python::Told {
                wake: check.into(),
                ..python::Told::default()
            },
            Err(Gone::Broken) => return None,
        };
        let model = model.map(Looks::part);
        found.add(settings.part()?);
        found.add(python.wake);
        let mut later = None;
        if let Some(client) = client {
            let (first, rest) = client.told()?;
            found.add(first.voices);
            found.add(first.speech_model);
            if let Some(model) = model {
                found.add(model?);
            }
            found.add(first.rest);
            later = Some(rest);
        } else if let Some(model) = model {
            found.add(model?);
        }
        found.add(private.part()?);
        found.add(programs.part()?);
        if let Some(rest) = &mut later {
            found.add(std::mem::take(&mut rest.speech));
        }
        found.add(around::migration(known));
        let Some(rest) = later else {
            found.notes.clear(); // nothing of a computer that Jarvis itself does not run on
            found.add(python.server);
            if known.strata.serves_others() {
                found.notes.push(jarvis_services::said("backend_in_clear"));
            }
            found.add(notes.map_or_else(|| Some(Part::default()), Looks::part)?);
            found.add(updates.map_or_else(|| Some(Part::default()), Looks::part)?);
            return Some(report);
        };
        found.add(rest.spotify);
        found.add(rest.server);
        found.add(python.server);
        found.add(rest.read.unread);
        match notes {
            Some(notes) => found.add(notes.part()?),
            None => found.add(server::far(known, wants)),
        }
        found.add(rest.around);
        if let Some(updates) = updates {
            found.add(updates.part()?);
        }
        if let Some(plugins) = plugins {
            found.add(plugins.part()?);
        }
        found.add(around::persona(known));
        found.notes.extend(rest.read.unknown);
        report.verified = rest.read.verified;
        Some(report)
    }

    /// The same without what a terminal would act on. A server, a program or the name of a file may
    /// hold such letters, and a line end, after which it could tell of a check of its own.
    fn printable(mut self) -> Self {
        for check in &mut self.found.checks {
            check.what = printable(&check.what);
            check.fix = printable(&check.fix);
        }
        for line in self.found.notes.iter_mut().chain(&mut self.verified) {
            *line = printable(line);
        }
        self
    }

    /// The lines for people: the checks with their fixes, the notes, and how many failed.
    fn lines(&self, coloured: bool) -> String {
        let status = |word, colour| marked(word, colour, coloured);
        let mut lines = Vec::new();
        for Check { ok, what, fix } in &self.found.checks {
            lines.push(match ok {
                true => format!("{} {what}", status("ok", "32")),
                false if fix.is_empty() => format!("{} {what}", status("FAIL", "1;31")),
                false => format!("{} {what}  -> {fix}", status("FAIL", "1;31")),
            });
        }
        let verified = self.verified.iter();
        lines.extend(verified.map(|file| format!("{} {file}", status("ok", "32"))));
        let notes = self.notes();
        lines.extend(notes.map(|note| format!("{} {note}", status("note", "36"))));
        lines.push(self.summary());
        lines.join("\n") + "\n"
    }

    fn notes(&self) -> impl Iterator<Item = String> {
        static NOTE: LazyLock<Option<Regex>> =
            LazyLock::new(|| Regex::new(r"^(?i:note):?\s+").ok());
        self.found.notes.iter().map(|note| match &*NOTE {
            Some(begin) => begin.replace(note, "").into_owned(),
            None => note.clone(),
        })
    }

    fn summary(&self) -> String {
        let count = self.found.checks.len() + self.verified.len();
        let failed: Vec<_> = self.found.checks.iter().filter(|check| !check.ok).collect();
        let count = match count {
            1 => say("one_check", &[]),
            count => say("checks", &[("count", &count.to_string())]),
        };
        if failed.is_empty() {
            return say("nothing_failed", &[("count", &count)]);
        }
        let what: Vec<_> = failed.iter().map(|check| check.what.as_str()).collect();
        let about = [
            ("count", &*count),
            ("failed", &failed.len().to_string()),
            ("what", &what.join(", ")),
        ];
        say("some_failed", &about)
    }

    /// The answer for an agent.
    fn fields(&self) -> Map<String, Value> {
        let check = |ok: bool, what: &str, fix: &str| {
            let (status, fix) = if ok { ("ok", "") } else { ("fail", fix) };
            json!({"status": status, "what": what, "fix": fix})
        };
        let checks = self.found.checks.iter();
        let checks = checks.map(|one| check(one.ok, &one.what, &one.fix));
        let verified = self.verified.iter().map(|file| check(true, file, ""));
        let checks: Vec<_> = checks.chain(verified).collect();
        let notes: Vec<_> = self.notes().collect();
        let fields = [
            ("checks", checks.into()),
            ("notes", notes.into()),
            ("summary", self.summary().into()),
        ];
        fields
            .map(|(name, value)| (name.to_owned(), value))
            .into_iter()
            .collect()
    }
}

/// The parts of a computer that Jarvis itself runs on.
struct Client {
    voices: Looks<Part>,
    speech_model: Looks<Part>,
    /// The workspace, the programs.
    before_sing: [Looks<Part>; 2],
    /// The microphone, the Azure wake word, the lock screen.
    after_sing: [Looks<Part>; 3],
    speech: [Looks<Part>; 2],
    spotify: Looks<Part>,
    server: Option<Looks<Part>>,
    around: Looks<Part>,
    read: mpsc::Receiver<models::Read>,
    progress: Progress,
}

/// What stands in the answer before and after the model's files.
struct First {
    voices: Part,
    speech_model: Part,
    rest: Part,
}

struct Rest {
    speech: Part,
    spotify: Part,
    server: Part,
    around: Part,
    read: models::Read,
}

impl Client {
    fn look(known: &Arc<Known>, wants: Wants) -> Self {
        let part = |name, does: fn(&Known) -> Part| look(known, name, MOST, does);
        let progress = Progress::new();
        let reading = progress.clone();
        let read = look(known, "voices", MOST, move |known| {
            models::read(known, wants.quick, reading)
        });
        let asks_server = known.strata.mode == Role::Local && !wants.no_service;
        Self {
            voices: part("voices", sound::voices),
            speech_model: part("speech_model", sound::speech_model),
            before_sing: [
                part("workspace", around::workspace),
                part("tools", sound::tools),
            ],
            after_sing: [
                part("source", sound::source),
                look(known, "azure", MOST * 2, sound::azure),
                part("lock", sound::lock),
            ],
            speech: [
                look(known, "speech_server", MOST, move |known| {
                    sound::speech_server(known, wants.essential)
                }),
                look(known, "speech_process", MOST * 2, move |known| {
                    sound::speech_process(known, wants.no_service)
                }),
            ],
            spotify: look(known, "spotify", MOST, move |known| {
                around::spotify(known, wants.essential)
            }),
            server: asks_server.then(|| {
                look(known, "server", python::most(wants) + MOST, move |known| {
                    server::here(known, wants)
                })
            }),
            around: part("around", around::around),
            read: read.comes,
            progress,
        }
    }

    fn told(self) -> Option<(First, Rest)> {
        let all = |parts: Vec<Looks<Part>>| {
            let mut whole = Part::default();
            for part in parts {
                whole.add(part.part()?);
            }
            Some(whole)
        };
        let mut read = self.files()?;
        let mut rest = all(self.before_sing.into())?;
        rest.add(std::mem::take(&mut read.sing));
        rest.add(all(self.after_sing.into())?);
        let first = First {
            voices: self.voices.part()?,
            speech_model: self.speech_model.part()?,
            rest,
        };
        let rest = Rest {
            speech: all(self.speech.into())?,
            spotify: self.spotify.part()?,
            server: all(self.server.into_iter().collect())?,
            around: self.around.part()?,
            read,
        };
        Some((first, rest))
    }

    /// Waits for the model files as long as something comes of their drive.
    fn files(&self) -> Option<models::Read> {
        loop {
            match self.read.recv_timeout(Duration::from_millis(200)) {
                Ok(read) => return Some(read),
                Err(mpsc::RecvTimeoutError::Disconnected) => return None,
                Err(mpsc::RecvTimeoutError::Timeout) => {}
            }
            if u128::from(self.progress.silent()) > SILENT.as_millis() {
                let unread = slow("voices", SILENT).into();
                return Some(models::Read {
                    unread,
                    ..models::Read::default()
                });
            }
        }
    }
}
