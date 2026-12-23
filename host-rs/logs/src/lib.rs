//! Jarvis's log files, for a Rust program that no Python process started (ADR 0074).
//!
//! ```no_run
//! # fn example(state: &std::path::Path, settings: Option<&jarvis_settings::Settings>) {
//! use jarvis_logs::{Labels, LogFiles};
//! let files = LogFiles::open(state, "print", settings);
//! let labels = Labels { channel: "ask".into(), source: "typed".into(), ..Labels::default() };
//! jarvis_log::write_to(Some(files.place(labels))); // on each thread that logs
//! # }
//! ```
//!
//! Files, folders, limits and lines are those of `jarvis/logfiles.py`, and a line is checked as
//! `jarvis_host/childlog.py` checks one of a program that Python started. Numbers and words are in
//! `contracts/logs.json` and `contracts/texts.json`.
//!
//! - **Every process has files of its own**, made with `O_EXCL`, so nobody waits for anybody. What
//!   programs share is the clean-up, and there a file that is gone already is no error.
//! - **A line is written where it is logged**, as in Python: no thread and no queue, so nothing is left
//!   to write when the program ends. The first line makes the file.
//! - **What cannot be written is counted.** The next line says how many (`dropped`), and the standard
//!   error says once why.

mod files;
mod line;
mod model_log;

use std::{
    env,
    io::{self, Write as _},
    os::fd::{AsFd, AsRawFd as _},
    path::{Path, PathBuf},
    sync::{Arc, Mutex, PoisonError},
    thread::{self, JoinHandle},
};

use jarvis_contracts::{Json, LOGS, TEXTS};
use jarvis_log::{Event, Level, Place};
use jarvis_settings::{Settings, folders::Folders};
use jiff::{Timestamp, ZonedDateTime};
use serde_json::{Value, json};

use crate::{files::Files, line::Line};

pub use files::is_day;

const FILES: Json = LOGS.at("files");
const SAID: Json = TEXTS.at("log_files");
/// The folder of the logs in Jarvis's state folder.
pub const FOLDER: &str = FILES.at("folder").words();
/// How the name of a log file ends.
pub const ENDING: &str = FILES.at("ending").words();
const LEVEL: &str = "JARVIS_LOG_LEVEL";
const MIB: u64 = 1 << 20;

/// How bad a level is, by the names Python knows. 0 for any other.
pub fn severity(level: &str) -> u8 {
    match level {
        "CRITICAL" | "FATAL" => 50,
        "ERROR" => 40,
        "WARNING" | "WARN" => 30,
        "INFO" => 20,
        "DEBUG" => 10,
        _ => 0,
    }
}

/// Whose request the lines of a place are about. Empty is unknown. What a line says itself holds.
#[derive(Clone, Debug, Default)]
pub struct Labels {
    pub request: String,
    /// The transcript's.
    pub session: String,
    pub account: String,
    /// Where the request came from: `web`, `acp` or `ask`.
    pub channel: String,
    /// How it was given: `typed` or `job`.
    pub source: String,
}

/// What `[logging]` says.
#[derive(Clone, Copy, Debug)]
struct Rules {
    level: u8,
    file_bytes: u64,
    keep_days: i64,
    total_bytes: u64,
}

impl Rules {
    /// `named` is the level of the environment, which goes before the one of the settings.
    fn of(settings: Option<&Settings>, named: &str) -> Self {
        let usual;
        let logging = match settings {
            Some(settings) => &settings.values["logging"],
            None => {
                usual = defaults();
                &usual
            }
        };
        let mib = |name: &str| logging[name].as_u64().unwrap_or(1) * MIB;
        let level = match severity(named) {
            0 => severity(&logging["level"].as_str().unwrap_or("info").to_uppercase()),
            level => level,
        };
        Self {
            level,
            file_bytes: mib("max_file_mb"),
            keep_days: logging["keep_days"].as_i64().unwrap_or(1),
            total_bytes: mib("max_total_mb"),
        }
    }
}

/// A line that a child wrote on its standard error, checked and without secrets, for a place of this
/// program. What is no line of a log is one that says so much.
pub fn of_child(said: &str) -> String {
    let labels = Labels::default();
    let now = Timestamp::now();
    let line = Line::read(said, &labels, "", now).or_else(|| {
        let output = json!({"level": "WARNING", "event": "program.output", "msg": said});
        Line::read(&output.to_string(), &labels, "", now)
    });
    line.map(|line| line.text().trim_end().to_owned())
        .unwrap_or_default()
}

/// `[logging]` of a file that does not name it.
fn defaults() -> Value {
    let nowhere = PathBuf::from("/nonexistent");
    let folders = Folders {
        home: nowhere.clone(),
        config: nowhere.clone(),
        state: nowhere.clone(),
        data: nowhere,
    };
    let mut settings = jarvis_settings::parse("", &folders).expect("an empty file is no mistake");
    settings.values["logging"].take()
}

/// The log files of this process. A clone writes to the same ones.
#[derive(Clone)]
pub struct LogFiles(Arc<Shared>);

struct Shared {
    state: PathBuf,
    /// What the lines and the names of the files call the program.
    name: String,
    level: u8,
    keep_days: i64,
    files: Mutex<Files>,
}

impl LogFiles {
    /// The files of the program `process` (`print`, `acp`, `web`) in Jarvis's folder `state`. Without
    /// settings, as when their file cannot be read, the defaults hold.
    ///
    /// Sets the level of the whole program: that of `JARVIS_LOG_LEVEL`, else of the settings.
    /// Nothing is made on the disk before the first line.
    pub fn open(state: &Path, process: &str, settings: Option<&Settings>) -> Self {
        let named = env::var(LEVEL).unwrap_or_default().trim().to_uppercase();
        if severity(&named) == 0 && !matches!(named.as_str(), "" | "NOTSET") {
            let said = SAID.at("no_level").words().replace("{name}", &named);
            let _ = writeln!(io::stderr(), "{said}");
        }
        let rules = Rules::of(settings, &named);
        jarvis_log::set_level(match rules.level {
            ..20 => "DEBUG",
            20..30 => "INFO",
            30..40 => "WARNING",
            _ => "ERROR", // a worse one is left out below
        });
        Self::with(state, process, rules)
    }

    fn with(state: &Path, process: &str, rules: Rules) -> Self {
        let name = files::plain_name(process);
        Self(Arc::new(Shared {
            state: state.to_owned(),
            level: rules.level,
            keep_days: rules.keep_days,
            files: Mutex::new(Files::new(state.join(FOLDER), &name, rules)),
            name,
        }))
    }

    /// Where lines go that are about `labels`, for `jarvis_log::write_to` and the toolbox. Any number
    /// of places and threads may write at once.
    pub fn place(&self, labels: Labels) -> Place {
        let shared = Arc::clone(&self.0);
        Arc::new(move |line| shared.take(line, &labels))
    }

    /// Deletes the days in another folder of logs that are too old by the settings, too. It is open, so
    /// that nobody can put a link in its place.
    pub fn prune(&self, folder: impl AsFd) {
        let folder = format!("/proc/self/fd/{}", folder.as_fd().as_raw_fd());
        files::prune(
            Path::new(&folder),
            self.0.keep_days,
            ZonedDateTime::now().date(),
        );
    }

    /// Moves the model server's log into the log folder once it is large, on a thread of its own. A
    /// look at its size is all it takes otherwise, so ask at the start and after each request.
    pub fn move_model_log(&self) -> Option<JoinHandle<()>> {
        let log = self.0.state.join(FILES.at("model_log").words());
        const FULL: u64 = FILES.at("model_log_bytes").whole() as u64;
        if log.symlink_metadata().ok()?.len() <= FULL {
            return None;
        }
        let logs = self.0.state.join(FOLDER);
        let place = self.place(Labels::default());
        let mover = thread::Builder::new().name("jarvis-model-log".into());
        let moves = move || {
            jarvis_log::write_to(Some(place));
            tell_of_move(model_log::moved(&log, &logs, FULL));
        };
        mover.spawn(moves).ok()
    }
}

fn tell_of_move(moved: io::Result<u64>) {
    match moved {
        Ok(0) => {}
        Ok(bytes) => {
            const WORDS: &str = SAID.at("model_log_moved").words();
            Event::new(Level::Info, "logs.model_log_moved", WORDS)
                .count("bytes", bytes)
                .write();
        }
        Err(error) => {
            let words = "The model server's log could not be moved aside";
            Event::new(Level::Warning, "logs.model_log_kept", words)
                .error(format!("{:?}", error.kind()))
                .write();
        }
    }
}

impl Shared {
    fn take(&self, said: &str, labels: &Labels) {
        // All of the work on the text is done before the lock.
        let line = Line::read(said, labels, &self.name, Timestamp::now());
        if line.as_ref().is_some_and(|line| line.level < self.level) {
            return;
        }
        let mut files = self.files.lock().unwrap_or_else(PoisonError::into_inner);
        match line {
            Some(line) => files.put(line),
            None => files.lost(1),
        }
    }
}

#[cfg(test)]
mod tests;
