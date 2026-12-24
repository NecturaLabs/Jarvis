//! `jarvisctl -p`: answers one request, typed or piped, and prints the reply.

use std::{
    io::{self, IsTerminal as _, Read as _, Write as _},
    path::Path,
    process::ExitCode,
    sync::{Arc, Mutex, PoisonError},
    thread,
    time::SystemTime,
};

use jarvis_agent::{
    expire::expire,
    groups,
    modes::Shared,
    request::{Jarvis, Reply, Wish, new_part},
    run::{Hears, Progress},
    server::Servers,
};
use jarvis_logs::{Labels, LogFiles};
use jarvis_operations::{Front, Voice};
use jarvis_program::log;
use jarvis_services::{Place, signals::heard};
use jarvis_settings::words::strip;
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use jarvis_tools_web::wire::{System, authorities};
use serde_json::{Map, Value};
use signal_hook::{
    consts::{SIGHUP, SIGINT, SIGTERM},
    iterator::Signals,
    low_level::emulate_default_handler,
};

use crate::{
    agent,
    door::{Answer, Undone, noted},
    line::LINE,
    pace::Pace,
    status::{self, Settings},
    switch,
};

/// More than any model reads. What is longer is told so by its first part.
const LONGEST: u64 = 16 << 20;
/// The exit code when there is nothing to answer, or nobody who could.
const REFUSED: u8 = 2;
/// Whom the web tools trust to say who a site is.
pub const PUBLIC: &str = "/etc/ssl/certs/ca-certificates.crt";

fn said(name: &str) -> &'static str {
    LINE.print.get(name).map_or("", String::as_str)
}

/// An agent gets no answer: it is told what to use.
pub fn refusal() -> Answer {
    let said = agent::told("print", Map::new(), &[said("agent").into()], REFUSED);
    Answer::Said(said, REFUSED)
}

/// Works out the answer to these words, and to what is piped in, once the settings are read.
pub fn answer(words: &str, version: String, place: Place) -> Result<Answer, Undone> {
    let Settings { values, notes } = status::settings(&place)?;
    let words = words.to_owned();
    let answer = Answer::Goes(Box::new(move || {
        let Some(words) = asked(&words) else {
            return refused(said("no_words"));
        };
        let stop = Stop::default();
        let signal = Arc::new(Mutex::new(None));
        listen(&stop, &signal);
        let reply = worked_out(&words, values, &place, &version, &stop);
        let signal = signal.lock().unwrap_or_else(PoisonError::into_inner).take();
        if let Some(signal) = signal {
            // It ends as any program that the signal ends, and whoever started it can tell.
            let _ = emulate_default_handler(signal);
        }
        match reply {
            Ok(reply) => match writeln!(io::stdout(), "{}", reply.text) {
                Ok(()) => ExitCode::SUCCESS,
                Err(_) => ExitCode::FAILURE,
            },
            Err(why) => refused(&why),
        }
    }));
    Ok(noted(notes, answer, false))
}

fn refused(why: &str) -> ExitCode {
    let _ = writeln!(io::stderr(), "jarvisctl: {why}");
    ExitCode::from(REFUSED)
}

/// The words of the command line, and under them what is piped in.
fn asked(words: &str) -> Option<String> {
    let mut piped = Vec::new();
    let input = io::stdin();
    if !input.is_terminal() {
        // What was read before an error is there all the same.
        let _ = input.lock().take(LONGEST).read_to_end(&mut piped);
    }
    let piped = String::from_utf8_lossy(&piped);
    let parts = [strip(words), strip(&piped)].map(str::to_owned);
    let parts: Vec<_> = parts.into_iter().filter(|part| !part.is_empty()).collect();
    (!parts.is_empty()).then(|| parts.join("\n\n"))
}

/// A signal stops the request, and what its tools run. A second one ends this program at once.
fn listen(stop: &Stop, came: &Arc<Mutex<Option<i32>>>) {
    // One that `nohup` or a script has this program ignore stays ignored.
    let Ok(mut signals) = Signals::new(heard(&[SIGINT, SIGTERM, SIGHUP])) else {
        return;
    };
    let (stop, came) = (stop.clone(), came.clone());
    thread::spawn(move || {
        for signal in signals.forever() {
            let mut came = came.lock().unwrap_or_else(PoisonError::into_inner);
            let is_second = came.replace(signal).is_some();
            stop.set(); // only now, so that whoever sees it can tell which signal it was
            if is_second {
                let _ = emulate_default_handler(signal);
            }
        }
    });
}

fn worked_out(
    words: &str,
    mut settings: Map<String, Value>,
    place: &Place,
    version: &str,
    stop: &Stop,
) -> Result<Reply, String> {
    let files = LogFiles::open(
        Path::new(&place.state),
        "print",
        place.settings().ok().as_ref(),
    );
    let log = files.place(Labels {
        channel: Front::Ask.name().into(),
        source: "typed".into(),
        ..Labels::default()
    });
    log::write_to(Some(log.clone()));
    let servers = Servers::of(&mut settings, place)?;
    expire(place, &settings["privacy"], SystemTime::now());
    let roots = authorities(Path::new(PUBLIC))?;
    let wire = System::new(roots).map_err(|error| error.to_string())?;
    let here = jarvis_toolbox::Place::here("/proc/self/exe", Some(log));
    let toolbox = Toolbox::new(here, Arc::new(wire)).map_err(|error| error.to_string())?;
    let jarvis = Jarvis {
        front: Front::Ask,
        place,
        settings: &settings,
        version,
        part: new_part(),
        toolbox: Arc::new(toolbox),
        groups: &groups::all,
        models: &|setup, request| servers.asks(setup, request),
        modes: &Shared {
            place,
            values: &settings,
            busy: switch::busy,
        },
        voice: Voice::default(),
        logs: Some(&|labels| files.place(labels)),
    };
    let mut talk = jarvis.talk()?;
    let hears = Terminal {
        shows: io::stderr().is_terminal(),
        pace: Mutex::default(),
    };
    jarvis.answer(&mut talk, &Wish::of(words), &hears, stop)
}

/// Says how a request goes beside its reply.
struct Terminal {
    shows: bool,
    pace: Mutex<Pace>,
}

impl Hears for Terminal {
    fn waking(&self) {
        let _ = writeln!(io::stderr(), "{}", said("waking"));
    }

    fn shows(&self) -> bool {
        self.shows
    }

    fn progress(&self, now: &Progress) {
        let mut pace = self.pace.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(line) = pace.line(now) {
            let _ = io::stderr().write_all(line.as_bytes());
        }
    }
}
