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
use jarvis_settings::{Migration, Settings, folders::pure};
use regex::Regex;
use serde_json::{Map, Value, json};

use crate::{
    agent,
    doctor::{
        digests::Progress,
        words::{Check, KNOWS, Part, say},
    },
    door::{Answer, Done, Undone, noted},
    forget::marked,
    journal::is_coloured,
    line::Asked,
};
pub use children::Mine;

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
    /// What was found, or a failed check that says why nothing was.
    fn told(self) -> Result<T, Check> {
        let left = self.most.saturating_sub(self.began.elapsed());
        self.comes.recv_timeout(left).map_err(|why| match why {
            mpsc::RecvTimeoutError::Timeout => slow(self.name, self.most),
            mpsc::RecvTimeoutError::Disconnected => broken(self.name),
        })
    }
}

impl Looks<Part> {
    fn part(self) -> Part {
        self.told().unwrap_or_else(Part::from)
    }
}

/// Says that this program has a fault where it looks at a part.
fn broken(name: &str) -> Check {
    let about = [("what", &*KNOWS.parts[name])];
    Check::of(false, "broken", "broken_fix", &about)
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

impl Known {
    fn of(place: Place, settings: Settings) -> Option<Self> {
        let environment = Path::new(&place.python).ancestors().nth(2)?.to_owned();
        Some(Self {
            strata: Strata::of(&settings.values, Mode::Normal),
            values: settings.values,
            migration: settings.migration,
            home: place.home().to_owned(),
            checkout: environment.parent().unwrap_or(&environment).to_owned(),
            environment,
            place,
        })
    }
}

/// The lines about what is wrong with this computer for the services of a new version, before they
/// start: a file, a program or a device. Nothing is asked that runs, or that is elsewhere. What it
/// starts is for the [`Mine`] of the caller to end.
pub fn before_a_start(place: Place, settings: Settings) -> Vec<String> {
    let Some(known) = Known::of(place, settings).map(Arc::new) else {
        return vec![Undone::fault().why];
    };
    let wants = Wants {
        essential: true,
        quick: true,
        wait: false,
        no_service: true,
    };
    let mut report = Report::before_a_start(&known, wants).printable();
    report.found.checks.retain(|check| !check.ok);
    let checks = report.found.checks.iter();
    checks.map(|check| check.line(is_coloured())).collect()
}

/// The answer.
pub fn answer(asked: &Asked, agent: bool, place: Place) -> Done {
    let wants = Wants {
        essential: asked.has("--essential"),
        quick: asked.has("--quick"),
        wait: asked.has("--wait"),
        no_service: asked.has("--no-service"),
    };
    // Every part goes by them.
    let read = place.settings().map_err(|why| Undone::wrong(&why.0))?;
    let retired = read.migration.retired.iter();
    let errors: Vec<_> = retired.map(|note| format!("config: {note}")).collect();
    let known = Known::of(place, read).ok_or_else(Undone::fault)?;
    let children = Mine::from_now_on();
    let report = Report::of(&Arc::new(known), wants).printable();
    drop(children);
    let code = u8::from(report.found.checks.iter().any(|check| !check.ok));
    if agent {
        let said = agent::told("doctor", report.fields(), &errors, code);
        return Ok(Answer::Said(said, code));
    }
    let said = Answer::Said(report.lines(is_coloured()), code);
    Ok(noted(errors, said, agent))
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
    /// Looks at every part at the same time, and puts what they found in order.
    fn of(known: &Arc<Known>, wants: Wants) -> Self {
        let role = known.strata.mode;
        let part = |name, does: fn(&Known) -> Part| look(known, name, MOST, does);
        let python = look(known, "wake", python::MOST + MOST, python::ask);
        let far = (role != Role::Local && !wants.no_service).then(|| {
            look(known, "server", server::STARTS + MOST, move |known| {
                server::of_others(known, wants)
            })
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
        let wake = python.told().map_or_else(Part::from, |told| told.wake);
        let maybe = |part: Option<Looks<Part>>| part.map(Looks::part).unwrap_or_default();
        found.add(settings.part());
        found.add(wake);
        let mut later = None;
        if let Some(client) = client {
            let (first, rest) = client.told();
            found.add(first.voices);
            found.add(first.speech_model);
            found.add(maybe(model));
            found.add(first.rest);
            later = Some(rest);
        } else {
            found.add(maybe(model));
        }
        found.add(private.part());
        found.add(programs.part());
        if let Some(rest) = &mut later {
            found.add(std::mem::take(&mut rest.speech));
        }
        found.add(around::migration(known));
        let Some(rest) = later else {
            found.notes.clear(); // nothing of a computer that Jarvis itself does not run on
            found.add(maybe(far));
            if known.strata.serves_others() {
                found.notes.push(jarvis_services::said("backend_in_clear"));
            }
            found.add(maybe(notes));
            found.add(maybe(updates));
            return report;
        };
        found.add(rest.spotify);
        found.add(rest.server);
        found.add(maybe(far));
        found.add(rest.read.unread);
        match notes {
            Some(notes) => found.add(notes.part()),
            None => found.add(server::far(known, wants)),
        }
        found.add(rest.around);
        found.add(maybe(updates));
        found.add(maybe(plugins));
        found.add(around::persona(known));
        found.notes.extend(rest.read.unknown);
        report.verified = rest.read.verified;
        report
    }

    /// Looks at what the services need of this computer.
    fn before_a_start(known: &Arc<Known>, wants: Wants) -> Self {
        let part = |name, does: fn(&Known) -> Part| look(known, name, MOST, does);
        let settings = part("settings", server::settings);
        let model = (known.strata.mode != Role::Remote).then(|| part("model", server::model));
        let here = (known.strata.mode != Role::Backend).then(|| {
            let wake = look(known, "wake", python::MOST + MOST, python::ask);
            (
                wake,
                part("programs", programs::engines),
                Needs::look(known, wants),
            )
        });
        let mut report = Self::default();
        let found = &mut report.found;
        found.add(programs::starts(known));
        found.add(settings.part());
        found.add(model.map(Looks::part).unwrap_or_default());
        if let Some((wake, engines, needs)) = here {
            found.add(wake.told().map_or_else(Part::from, |told| told.wake));
            found.add(engines.part());
            let (first, _) = needs.told();
            found.add(first.voices);
            found.add(first.speech_model);
            found.add(first.rest);
        }
        report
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
        let checks = self.found.checks.iter();
        let mut lines: Vec<_> = checks.map(|check| check.line(coloured)).collect();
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
    needs: Needs,
    speech: [Looks<Part>; 2],
    spotify: Looks<Part>,
    server: Option<Looks<Part>>,
    around: Looks<Part>,
}

/// The files, programs and devices of such a computer.
struct Needs {
    voices: Looks<Part>,
    speech_model: Looks<Part>,
    /// The workspace, the programs.
    before_sing: [Looks<Part>; 2],
    /// The microphone, the Azure wake word, the lock screen.
    after_sing: [Looks<Part>; 3],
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
        let asks_server = known.strata.mode == Role::Local && !wants.no_service;
        Self {
            needs: Needs::look(known, wants),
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
                look(known, "server", server::STARTS + MOST, move |known| {
                    server::here(known, wants)
                })
            }),
            around: part("around", around::around),
        }
    }

    fn told(self) -> (First, Rest) {
        let (first, read) = self.needs.told();
        let rest = Rest {
            speech: all(self.speech),
            spotify: self.spotify.part(),
            server: all(self.server),
            around: self.around.part(),
            read,
        };
        (first, rest)
    }
}

/// What these parts found, one after the other.
fn all(parts: impl IntoIterator<Item = Looks<Part>>) -> Part {
    let mut whole = Part::default();
    parts.into_iter().for_each(|part| whole.add(part.part()));
    whole
}

impl Needs {
    fn look(known: &Arc<Known>, wants: Wants) -> Self {
        let part = |name, does: fn(&Known) -> Part| look(known, name, MOST, does);
        let progress = Progress::new();
        let reading = progress.clone();
        let read = look(known, "voices", MOST, move |known| {
            models::read(known, wants.quick, reading)
        });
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
            read: read.comes,
            progress,
        }
    }

    fn told(self) -> (First, models::Read) {
        let mut read = self.files();
        let mut rest = all(self.before_sing);
        rest.add(std::mem::take(&mut read.sing));
        rest.add(all(self.after_sing));
        let first = First {
            voices: self.voices.part(),
            speech_model: self.speech_model.part(),
            rest,
        };
        (first, read)
    }

    /// Waits for the model files as long as something comes of their drive.
    fn files(&self) -> models::Read {
        let without = |check: Check| models::Read {
            unread: check.into(),
            ..models::Read::default()
        };
        loop {
            match self.read.recv_timeout(Duration::from_millis(200)) {
                Ok(read) => return read,
                Err(mpsc::RecvTimeoutError::Disconnected) => return without(broken("voices")),
                Err(mpsc::RecvTimeoutError::Timeout) => {}
            }
            if u128::from(self.progress.silent()) > SILENT.as_millis() {
                return without(slow("voices", SILENT));
            }
        }
    }
}
