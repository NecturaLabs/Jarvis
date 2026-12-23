//! `jarvisctl -p`: answers one request, typed or piped, and prints the reply (`cmd_print` of
//! `cli/frontends.py`).

use std::{
    env,
    io::{self, IsTerminal as _, Read as _, Write as _},
    path::Path,
    process::ExitCode,
    sync::{Arc, Mutex, PoisonError},
    thread,
    time::SystemTime,
};

use jarvis_acp::Pace;
use jarvis_agent::{
    expire::expire,
    groups,
    request::{Jarvis, Modes, Reply, new_part},
    run::{Hears, Progress},
    server::Servers,
};
use jarvis_logs::{Labels, LogFiles};
use jarvis_operations::Front;
use jarvis_program::log;
use jarvis_services::{Mode, Place, mode, signals::heard};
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
    door::{Answer, PYTHON, installed, noted},
    line::LINE,
    profile,
    status::{self, Settings},
};

/// Has this program answer, not Python, until its own is the usual one.
const WANTED: &str = "JARVIS_ASK_RUST";
const OPTIONS: [&str; 2] = ["-p", "--print"];
/// More than any model reads. What is longer is told so by its first part.
const LONGEST: u64 = 16 << 20;
/// The exit code when there is nothing to answer, or nobody who could.
const REFUSED: u8 = 2;
/// Whom the web tools trust to say who a site is.
const PUBLIC: &str = "/etc/ssl/certs/ca-certificates.crt";

pub fn is_wanted() -> bool {
    env::var_os(WANTED).is_some_and(|wanted| wanted == "1")
}

/// The words of a line that is `-p` and nothing else. `None` for any other, which Python reads.
pub fn given<'a>(line: &[&'a str]) -> Option<&'a str> {
    match *line {
        [option] if OPTIONS.contains(&option) => Some(""),
        [option] => option.strip_prefix("--print="),
        [option, words] if OPTIONS.contains(&option) && !words.starts_with('-') => Some(words),
        _ => None,
    }
}

fn said(name: &str) -> &'static str {
    LINE.print.get(name).map_or("", String::as_str)
}

/// `None` for Python, before anything was read from the standard input.
pub fn answer(words: &str, for_agent: bool, environment: &Path) -> Option<Answer> {
    if for_agent {
        let said = agent::told("print", Map::new(), &[said("agent").into()], REFUSED);
        return Some(Answer::Said(said, REFUSED));
    }
    let place = profile::place(&environment.join(PYTHON))?;
    let version = installed(environment)?;
    let Settings { values, notes } = status::settings(&place)?;
    if values["agent"]["engine"] != "rust" {
        return None;
    }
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
    Some(noted(notes, answer, false))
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
        groups: groups::all,
        models: &|setup, request| servers.asks(setup, request),
        modes: &Follows(place),
        files: Some(&files),
    };
    let setup = jarvis.setup(jarvis.modes.current())?;
    let hears = Terminal {
        shows: io::stderr().is_terminal(),
        pace: Mutex::default(),
    };
    jarvis.answer(words, setup, &hears, stop)
}

/// The mode that all of Jarvis is in.
struct Follows<'a>(&'a Place);

impl Modes for Follows<'_> {
    fn current(&self) -> Mode {
        mode::current(self.0)
    }

    fn switch(&self, _: Mode, _: &dyn Fn()) -> Result<(), String> {
        Err("Changing the model is not possible from here yet.".into())
    }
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
        let now = jarvis_acp::Progress {
            doing: now.doing.clone(),
            tokens: now.tokens,
            rate: now.rate,
        };
        let mut pace = self.pace.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(line) = pace.line(&now) {
            let _ = io::stderr().write_all(line.as_bytes());
        }
    }
}
