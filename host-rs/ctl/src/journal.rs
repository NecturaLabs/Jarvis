//! `jarvisctl logs`: what the services write to the journal, as it comes
//! (`jarvis_host/logview.py`).

use std::{
    env,
    io::{BufRead as _, BufReader, ErrorKind, IsTerminal, Write as _, stderr, stdout},
    os::unix::process::ExitStatusExt as _,
    process::{Child, ChildStdout, Command, ExitCode, Stdio, exit},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    thread,
};

use jarvis_contracts::LOGS;
use jarvis_services::{
    reason,
    units::{JARVIS, SPEECH, STRATA},
};
use jiff::{Timestamp, tz::TimeZone};
use rustix::process::{Pid, Signal, kill_process};
use serde_json::{Map, Value};
use signal_hook::{consts::SIGINT, flag, iterator::Signals};

use crate::{logs, shown::said};

const FIELDS: &str = "MESSAGE,PRIORITY,_SYSTEMD_USER_UNIT,USER_UNIT,COREDUMP_USER_UNIT";
/// How the lines of an error in Python begin.
const TRACEBACK: &str = LOGS.at("traceback").words();
/// The journal's priorities, by number.
const LEVELS: [&str; 8] = [
    "CRIT", "CRIT", "CRIT", "ERROR", "WARN", "NOTE", "INFO", "DEBUG",
];

logs::pattern!(
    PYTHON_LOG,
    r"\A(DEBUG|INFO|WARNING|ERROR|CRITICAL) ([\w.]+): "
);
logs::pattern!(
    MODEL_PROBE,
    r#"\AHTTP Request: GET https?://[^\s?"\#]+/v1/models "HTTP/[\d.]+ 200 OK"\z"#
);

/// Shows the services' journals until Ctrl+C.
pub fn follow(settings: &Map<String, Value>) -> Box<dyn FnOnce() -> ExitCode> {
    let units = match settings["strata"]["mode"].as_str() {
        Some("remote") => vec![JARVIS, SPEECH],
        Some("backend") => vec![STRATA],
        _ => vec![JARVIS, STRATA, SPEECH],
    };
    let mut journal = Command::new("journalctl");
    journal
        .arg("--user")
        .args(units.iter().flat_map(|unit| ["-u", unit]))
        .args(["-f", "-n", "30", "-o", "json"])
        .arg(format!("--output-fields={FIELDS}"))
        .args(["--all", "--no-pager", "--quiet"])
        .stdout(Stdio::piped());
    Box::new(move || {
        let read = journal.spawn().and_then(|mut journal| {
            let entries = journal.stdout.take().ok_or(ErrorKind::BrokenPipe)?;
            Ok(show(journal, entries))
        });
        read.unwrap_or_else(|why| {
            let why = said("no_journal", &[("why", &reason(&why))]);
            let _ = writeln!(stderr(), "{}", said("error", &[("why", &why)]));
            ExitCode::FAILURE
        })
    })
}

/// Shows what comes of the journal.
fn show(mut journal: Child, entries: ChildStdout) -> ExitCode {
    let interrupted = Arc::new(AtomicBool::new(false));
    let _ = flag::register(SIGINT, interrupted.clone());
    let id = Pid::from_child(&journal);
    if let Ok(mut signals) = Signals::new([SIGINT]) {
        thread::spawn(move || {
            if signals.forever().next().is_some() {
                let _ = kill_process(id, Signal::TERM);
                exit(0);
            }
        });
    }
    let mut view = View::new(is_coloured());
    let mut entries = BufReader::new(entries);
    let mut line = Vec::new();
    while entries
        .read_until(b'\n', &mut line)
        .is_ok_and(|read| read > 0)
    {
        let shown = view.shown(&String::from_utf8_lossy(&line));
        if shown.is_some_and(|shown| !logs::tell(&shown)) {
            let _ = journal.kill();
            let _ = journal.wait();
            return ExitCode::SUCCESS;
        }
        line.clear();
    }
    let ended = journal.wait();
    // Ctrl+C ends the journal's reader too, maybe before this program hears of it.
    if interrupted.load(Ordering::SeqCst) {
        return ExitCode::SUCCESS;
    }
    let code = ended.ok().and_then(|ended| {
        let signal = ended.signal().map(|signal| 256 - signal);
        u8::try_from(ended.code().or(signal)?).ok()
    });
    code.map_or(ExitCode::FAILURE, ExitCode::from)
}

/// Whether what is said on a terminal has colours, as `cliout.py` says it.
pub fn is_coloured() -> bool {
    takes_colour(&stdout())
}

/// Whether what is written there takes colour.
pub fn takes_colour(out: &impl IsTerminal) -> bool {
    let no_color = env::var_os("NO_COLOR").is_some_and(|no| !no.is_empty());
    !no_color && env::var_os("TERM").is_none_or(|kind| kind != "dumb") && out.is_terminal()
}

/// How the entries look, one after another.
struct View {
    coloured: bool,
    /// The level of the Jarvis record that the next line without one belongs to. The journal keeps
    /// each line of a record as an entry of its own.
    carried: String,
}

impl View {
    const fn new(coloured: bool) -> Self {
        Self {
            coloured,
            carried: String::new(),
        }
    }

    /// An entry as local time, service, level and message. `None` for one to leave out.
    fn shown(&mut self, line: &str) -> Option<String> {
        let entry: Map<String, Value> = serde_json::from_str(line).ok()?;
        let mut message = message(entry.get("MESSAGE"));
        if message.is_empty() {
            return None;
        }
        let (source, about) = source(&entry);
        let mut part = about.to_owned();
        let mut level = priority(entry.get("PRIORITY")).to_owned();
        let is_plain = matches!(level.as_str(), "INFO" | "LOG");
        if source == "Jarvis" && part.is_empty() {
            let of_python = PYTHON_LOG.captures(&message).map(|found| {
                let name = &found[2];
                let name = name.strip_prefix("jarvis_host.").unwrap_or(name);
                let name = name.strip_prefix("jarvis.").unwrap_or(name);
                (found[1].to_owned(), name.to_owned(), found[0].len())
            });
            if let Some((said, name, start)) = of_python {
                if is_plain {
                    level = match said.as_str() {
                        "CRITICAL" => "CRIT".into(),
                        "WARNING" => "WARN".into(),
                        _ => said,
                    };
                }
                self.carried.clone_from(&level);
                part = name;
                message.drain(..start);
                if level == "INFO" && part == "httpx" && MODEL_PROBE.is_match(&message) {
                    return None;
                }
            } else if is_plain {
                if message.starts_with(TRACEBACK) {
                    self.carried = "ERROR".into();
                }
                if !self.carried.is_empty() {
                    level.clone_from(&self.carried);
                }
            }
        } else if source == "Strata"
            && part.is_empty()
            && let Some(rest) = message.strip_prefix("[strata] ")
        {
            message = rest.to_owned();
        }
        Some(self.line(
            &time(entry.get("__REALTIME_TIMESTAMP")),
            source,
            &part,
            &level,
            &message,
        ))
    }

    fn line(&self, time: &str, source: &str, part: &str, level: &str, message: &str) -> String {
        let tag = format!("{source:<6}");
        let severity = format!("{level:<5}");
        let label = if part.is_empty() {
            String::new()
        } else {
            format!("[{part}] ")
        };
        let before = [time, &tag, &severity, &label];
        let width: usize = before.iter().map(|text| text.chars().count()).sum();
        let below = format!("\n{}", " ".repeat(width + 6));
        let message = message.replace('\n', &below);
        let paint = |text: &str, style: &str| {
            if self.coloured && !style.is_empty() && !text.is_empty() {
                format!("\x1b[{style}m{text}\x1b[0m")
            } else {
                text.to_owned()
            }
        };
        let of_source = match source {
            "Jarvis" => "1;36",
            "Strata" => "1;35",
            "Speech" => "1;34",
            _ => "1",
        };
        let of_level = match level {
            "CRIT" | "ERROR" => "1;31",
            "WARN" => "1;33",
            "NOTE" => "1",
            "DEBUG" => "2",
            _ => "",
        };
        format!(
            "{}  {}  {}  {}{message}",
            paint(time, "2"),
            paint(&tag, of_source),
            paint(&severity, of_level),
            paint(&label, "2"),
        )
    }
}

/// The message without what a terminal would act on. The journal gives one that is not all text
/// as its bytes.
fn message(value: Option<&Value>) -> String {
    let text = match value {
        Some(Value::String(text)) => text.clone(),
        Some(Value::Array(bytes)) => {
            let byte = |byte: &Value| u8::try_from(byte.as_u64()?).ok();
            let bytes: Option<Vec<u8>> = bytes.iter().map(byte).collect();
            String::from_utf8_lossy(&bytes.unwrap_or_default()).into_owned()
        }
        _ => String::new(),
    };
    let text = logs::ESCAPE.replace_all(&text, "").replace("\r\n", "\n");
    spaced(&logs::CONTROL.replace_all(&text, "\u{fffd}"))
        .trim_end()
        .to_owned()
}

/// Every tab as the spaces to the next fourth column.
fn spaced(text: &str) -> String {
    let mut spaced = String::with_capacity(text.len());
    let mut column = 0;
    for letter in text.chars() {
        match letter {
            '\t' => {
                let wide = 4 - column % 4;
                spaced.extend(std::iter::repeat_n(' ', wide));
                column += wide;
            }
            '\n' => {
                spaced.push('\n');
                column = 0;
            }
            _ => {
                spaced.push(letter);
                column += 1;
            }
        }
    }
    spaced
}

/// The service an entry is from, and whether systemd says it about the service.
fn source(entry: &Map<String, Value>) -> (&'static str, &'static str) {
    let of = |field: &str| match entry.get(field)?.as_str()? {
        JARVIS => Some("Jarvis"),
        STRATA => Some("Strata"),
        SPEECH => Some("Speech"),
        _ => None,
    };
    let about = || of("USER_UNIT").or_else(|| of("COREDUMP_USER_UNIT"));
    of("_SYSTEMD_USER_UNIT").map_or_else(
        || about().map_or(("System", ""), |name| (name, "systemd")),
        |name| (name, ""),
    )
}

fn priority(value: Option<&Value>) -> &'static str {
    let number = value.and_then(Value::as_str).filter(|text| text.len() == 1);
    let number = number.and_then(|text| text.parse::<usize>().ok());
    number
        .and_then(|number| LEVELS.get(number).copied())
        .unwrap_or("LOG")
}

/// The local time of an entry, or as many spaces.
fn time(value: Option<&Value>) -> String {
    let micros = value.and_then(Value::as_str);
    let micros = micros.filter(|text| text.bytes().all(|byte| byte.is_ascii_digit()));
    let at = micros
        .and_then(|text| text.parse::<i64>().ok())
        .and_then(|micros| Timestamp::from_second(micros / 1_000_000).ok());
    at.map_or_else(
        || " ".repeat(19),
        |at| {
            let at = at.to_zoned_datetime(TimeZone::system());
            at.strftime("%Y-%m-%d %H:%M:%S").to_string()
        },
    )
}
