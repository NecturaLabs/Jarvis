//! The log lines of the Rust programs that Python starts, as `contracts/logs.json` says (ADR 0074).
//!
//! ```
//! use jarvis_log::{Event, Level, Outcome};
//! Event::new(Level::Info, "web.request.ended", "A web request ended")
//!     .request("0123abcd")
//!     .outcome(Outcome::Ok)
//!     .count("duration_ms", 12)
//!     .write();
//! ```
//!
//! A line goes to the standard error, which Python reads, checks and writes to the log files. Python
//! gives the program a pipe that never makes it wait: a line that does not fit is dropped, and the
//! next one says how many were. A Rust program that has Jarvis's tools in itself gives them another place
//! (`write_to`), as one does that no Python started (`write_all_to`). The message and the names are constants of the code. What comes from
//! outside can only be a number or a code, so nobody's words get in.

use std::{
    cell::RefCell,
    fmt::{self, Display, Write as _},
    io::Write as _,
    process::ExitCode,
    sync::{
        Arc, OnceLock,
        atomic::{AtomicBool, AtomicU8, AtomicU64, Ordering},
    },
    time::{Duration, SystemTime, UNIX_EPOCH},
};

/// A pipe takes a line of this size whole or not at all.
const LINE_BYTES: usize = 4096;
const LONGEST_CODE: usize = 96;
const NOT_A_CODE: &str = "not-a-code";

/// Takes a line, a JSON object without the end of the line. It must not wait for long.
pub type Place = Arc<dyn Fn(&str) + Send + Sync>;

thread_local! {
    static PLACE: RefCell<Option<Place>> = const { RefCell::new(None) };
}

/// Gives the lines that this thread writes from now on to `place`, and none of them to the standard
/// error. `None` is the standard error again.
pub fn write_to(place: Option<Place>) {
    PLACE.set(place);
}

/// Where the lines of this thread go, for another one that works for it. `None` is the standard error.
pub fn place() -> Option<Place> {
    PLACE.with_borrow(Clone::clone)
}

static OF_ALL: OnceLock<Place> = OnceLock::new();

/// Gives the lines of every thread without a place of its own to `place`, for as long as the program
/// runs. Only the first call counts.
pub fn write_all_to(place: Place) {
    let _ = OF_ALL.set(place);
}

/// Where the lines of every thread go, when there is such a place: those of a child belong there, too.
pub fn place_of_all() -> Option<Place> {
    OF_ALL.get().cloned()
}

static LEAST: AtomicU8 = AtomicU8::new(Level::Info as u8);
static DROPPED: AtomicU64 = AtomicU64::new(0);
static PLAIN: AtomicBool = AtomicBool::new(false);

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Level {
    /// Measurements, and requests that change nothing and went well.
    Debug,
    /// What a tester's report is looked into with.
    Info,
    Warning,
    Error,
}

impl Level {
    const ALL: [(Self, &str); 4] = [
        (Self::Debug, "DEBUG"),
        (Self::Info, "INFO"),
        (Self::Warning, "WARNING"),
        (Self::Error, "ERROR"),
    ];

    fn name(self) -> &'static str {
        Self::ALL[self as usize].1
    }
}

/// What may happen thousands of times a minute gets a line every `EVERY` at most, which says how
/// many times it stands for. Those after the last line are in `rest`, which someone has to ask for.
pub struct Sometimes {
    /// In seconds since 1970; 0 before the first.
    last: AtomicU64,
    since: AtomicU64,
}

const EVERY: u64 = 10;

impl Sometimes {
    #[expect(clippy::new_without_default, reason = "it is for a static")]
    pub const fn new() -> Self {
        Self {
            last: AtomicU64::new(0),
            since: AtomicU64::new(0),
        }
    }

    /// Counts one more, and returns how many the line to write now stands for, if one is due.
    pub fn now(&self) -> Option<u64> {
        self.at(seconds())
    }

    /// How many no line stands for yet, once it is time for one, or `at_the_end` of the program.
    pub fn rest(&self, at_the_end: bool) -> Option<u64> {
        if self.since.load(Ordering::Relaxed) == 0 {
            return None;
        }
        if at_the_end {
            return Some(self.since.swap(0, Ordering::Relaxed));
        }
        self.due(seconds())
    }

    fn at(&self, now: u64) -> Option<u64> {
        self.since.fetch_add(1, Ordering::Relaxed);
        self.due(now)
    }

    fn due(&self, now: u64) -> Option<u64> {
        let last = self.last.load(Ordering::Relaxed);
        if now.abs_diff(last) < EVERY {
            return None;
        }
        // Of two threads that come here at once, one writes the line.
        self.last
            .compare_exchange(last, now, Ordering::Relaxed, Ordering::Relaxed)
            .ok()?;
        Some(self.since.swap(0, Ordering::Relaxed)).filter(|times| *times > 0)
    }
}

fn seconds() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

/// How something ended.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Ok,
    /// A rule or a limit said no.
    Refused,
    Failed,
    /// The user stopped it, or left.
    Stopped,
    Timeout,
    /// A restart cut it, and it goes on later.
    Cut,
}

impl Outcome {
    const fn name(self) -> &'static str {
        match self {
            Self::Ok => "ok",
            Self::Refused => "refused",
            Self::Failed => "failed",
            Self::Stopped => "stopped",
            Self::Timeout => "timeout",
            Self::Cut => "cut",
        }
    }
}

/// Writes only lines of this level or worse from now on: the `log_level` Python says at the start.
/// An unknown name changes nothing.
pub fn set_level(name: &str) {
    if let Some((level, _)) = Level::ALL.iter().find(|(_, known)| *known == name) {
        LEAST.store(*level as u8, Ordering::Relaxed);
    }
}

/// The least level that is written, for another program that is to log as this one does.
pub fn level() -> &'static str {
    Level::ALL[usize::from(LEAST.load(Ordering::Relaxed))].1
}

/// Writes each line as Python's `PlainFormatter` does from now on: for a command, whose standard error
/// a person reads and no program.
pub fn plain() {
    PLAIN.store(true, Ordering::Relaxed);
}

/// One line. Nothing is written before `write`.
#[must_use = "a line is written by `write`"]
pub struct Event {
    /// Empty when the level is not written.
    line: String,
    level: Level,
    name: &'static str,
    message: &'static str,
    /// Where its own fields begin in the line.
    fields: usize,
}

impl Event {
    /// `name` is one of the events in `contracts/logs.json`.
    pub fn new(level: Level, name: &'static str, message: &'static str) -> Self {
        let mut event = Self {
            line: String::new(),
            level,
            name,
            message,
            fields: 0,
        };
        if (level as u8) < LEAST.load(Ordering::Relaxed) {
            return event;
        }
        event.line.reserve(256);
        event.line.push('{');
        let _ = write!(event.line, "\"ts\":\"{}\"", stamp(SystemTime::now()));
        event.text("level", level.name());
        event.text("event", name);
        event.text("msg", message);
        event.fields = event.line.len();
        event
    }

    /// The ID the whole request has, from the page to the last tool.
    pub fn request(self, id: &str) -> Self {
        self.code("request", id)
    }

    pub fn outcome(self, outcome: Outcome) -> Self {
        self.code("outcome", outcome.name())
    }

    /// What kind of error it was, never its message: that may repeat what was asked.
    pub fn error(self, kind: impl Display) -> Self {
        self.code("error", kind)
    }

    pub fn took(self, duration: Duration) -> Self {
        let ms = u64::try_from(duration.as_millis()).unwrap_or(u64::MAX);
        self.count("duration_ms", ms)
    }

    pub fn count(mut self, name: &'static str, value: u64) -> Self {
        if !self.line.is_empty() {
            let _ = write!(self.line, ",\"{name}\":{value}");
        }
        self
    }

    pub fn flag(mut self, name: &'static str, value: bool) -> Self {
        if !self.line.is_empty() {
            let _ = write!(self.line, ",\"{name}\":{value}");
        }
        self
    }

    /// A whole number that can be below zero.
    pub fn whole(mut self, name: &'static str, value: i64) -> Self {
        if !self.line.is_empty() {
            let _ = write!(self.line, ",\"{name}\":{value}");
        }
        self
    }

    /// A finite number to the thousandth.
    pub fn part(mut self, name: &'static str, value: f64) -> Self {
        if !self.line.is_empty() {
            let rounded: f64 = format!("{value:.3}").parse().unwrap_or(value);
            let _ = write!(self.line, ",\"{name}\":{rounded:?}");
        }
        self
    }

    /// A short name without spaces, such as a route or a tool. Anything else is left out.
    pub fn code(mut self, name: &'static str, value: impl Display) -> Self {
        if !self.line.is_empty() {
            let value = value.to_string();
            let is_code = (1..=LONGEST_CODE).contains(&value.len()) && value.bytes().all(in_a_code);
            self.text(name, if is_code { &value } else { NOT_A_CODE });
        }
        self
    }

    pub fn write(mut self) {
        if self.line.is_empty() {
            return;
        }
        let dropped = DROPPED.swap(0, Ordering::Relaxed);
        if dropped > 0 {
            self = self.count("dropped", dropped);
        }
        self.line.push_str("}\n");
        // A copy, as whoever takes the line may write one too.
        let own = PLACE.try_with(|place| place.borrow().clone());
        let place = own.ok().flatten().or_else(|| OF_ALL.get().cloned());
        // Plain lines are for whoever reads a terminal: a place always gets JSON.
        if place.is_none() && PLAIN.load(Ordering::Relaxed) {
            self.line = self.plainly();
        }
        let line = self.line.as_bytes();
        let written = line.len() <= LINE_BYTES
            && match place {
                Some(place) => {
                    place(self.line.trim_end());
                    true
                }
                None => matches!(std::io::stderr().write(line), Ok(1..)),
            };
        if !written {
            DROPPED.fetch_add(dropped + 1, Ordering::Relaxed);
        }
    }

    /// `LEVEL jarvis: message [event=name field=value]`. No field's value has a quote in it.
    fn plainly(&self) -> String {
        let (level, name, message) = (self.level.name(), self.name, self.message);
        let fields = self.line[self.fields..].trim_end_matches("}\n");
        let fields = fields.replace(",\"", " ");
        let fields = fields.replace("\":", "=").replace('"', "");
        format!("{level} jarvis: {message} [event={name}{fields}]\n")
    }

    fn text(&mut self, name: &str, value: &str) {
        let _ = write!(self.line, "{}\"{name}\":\"", comma(&self.line));
        for letter in value.chars() {
            match letter {
                '"' | '\\' => self.line.extend(['\\', letter]),
                control if control.is_control() => self.line.push(' '),
                other => self.line.push(other),
            }
        }
        self.line.push('"');
    }
}

/// The line so far, for a test of what it says.
impl Display for Event {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str(&self.line)
    }
}

/// Logs that a program is ready. `level` is the `log_level` Python said, which holds from now on.
pub fn ready(version: &str, level: &str) {
    set_level(level);
    Event::new(Level::Info, "program.started", "The program started")
        .code("version", version)
        .code("log_level", level)
        .write();
}

/// A sentence of our own as one code: `no address to serve` as `no-address-to-serve`.
pub fn as_code(sentence: &str) -> String {
    let letters = sentence.chars().take(LONGEST_CODE);
    let kept = |letter: char| letter.is_ascii_alphanumeric();
    letters.map(|it| if kept(it) { it } else { '-' }).collect()
}

/// Logs why a program ends that should not. The line holds the sentence `why` as one code.
pub fn failed(why: &'static str) -> ExitCode {
    Event::new(
        Level::Error,
        "program.failed",
        "The program could not start or go on",
    )
    .outcome(Outcome::Failed)
    .code("reason", as_code(why))
    .write();
    ExitCode::FAILURE
}

/// Has every panic say only where it was: its message may hold part of a request, which never goes
/// to the log.
pub fn quiet_panics(name: &'static str) {
    std::panic::set_hook(Box::new(move |panic| {
        let line = Event::new(
            Level::Error,
            "program.panicked",
            "A part of the program failed",
        )
        .code("program", name);
        match panic.location() {
            Some(place) => line
                .code("file", source(place.file()))
                .count("line", u64::from(place.line())),
            None => line,
        }
        .write();
    }));
}

/// `file` from its crate's folder on, as in `engine/src/agent.rs`. A crate of another workspace is
/// compiled under its whole path, which names the home folder of whoever built it.
fn source(file: &str) -> String {
    let file = file.replace('\\', "/"); // as Windows writes it
    let crate_at = file.rfind("/src/").and_then(|at| file[..at].rfind('/'));
    crate_at
        .map_or(file.as_str(), |at| &file[at + 1..])
        .to_owned()
}

fn comma(line: &str) -> &'static str {
    if line.ends_with('{') { "" } else { "," }
}

fn in_a_code(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || b"_.:/+*-".contains(&byte)
}

/// `at` in UTC, to the millisecond.
pub fn stamp(at: SystemTime) -> String {
    let since = at.duration_since(UNIX_EPOCH).unwrap_or_default();
    let (days, second) = (since.as_secs() / 86_400, since.as_secs() % 86_400);
    // The calendar in eras of 400 years that begin in March, after Howard Hinnant's `civil_from_days`.
    let days = days + 719_468;
    let (era, day_of_era) = (days / 146_097, days % 146_097);
    let year_of_era =
        (day_of_era - day_of_era / 1460 + day_of_era / 36_524 - day_of_era / 146_096) / 365;
    let day_of_year = day_of_era - (365 * year_of_era + year_of_era / 4 - year_of_era / 100);
    let from_march = (5 * day_of_year + 2) / 153;
    let day = day_of_year - (153 * from_march + 2) / 5 + 1;
    let month = if from_march < 10 {
        from_march + 3
    } else {
        from_march - 9
    };
    let year = year_of_era + era * 400 + u64::from(month <= 2);
    format!(
        "{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}.{:03}Z",
        second / 3600,
        second / 60 % 60,
        second % 60,
        since.subsec_millis()
    )
}

#[cfg(test)]
mod tests {
    use std::{process::Command, sync::Mutex};

    use serde_json::Value;

    use super::*;

    fn contract() -> Value {
        let whole = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/logs.json");
        serde_json::from_slice(&std::fs::read(whole).unwrap()).unwrap()
    }

    fn read(event: Event) -> Value {
        serde_json::from_str(&(event.line + "}")).unwrap()
    }

    #[test]
    fn a_line_says_what_the_contract_names() {
        let line = read(
            Event::new(Level::Error, "web.request.ended", "It \"ended\" \\ here")
                .request("0123abcd")
                .outcome(Outcome::Timeout)
                .error(std::io::ErrorKind::BrokenPipe as u8)
                .took(Duration::from_millis(1500))
                .flag("resumed", true)
                .code("route", "/api/send"),
        );
        assert_eq!(line["msg"], "It \"ended\" \\ here");
        assert_eq!(line["request"], "0123abcd");
        assert_eq!(line["outcome"], "timeout");
        assert_eq!(line["duration_ms"], 1500);
        assert_eq!(line["resumed"], true);
        assert_eq!(line["route"], "/api/send");
    }

    #[test]
    fn a_person_reads_a_plain_line() {
        let event = Event::new(Level::Warning, "services.state_unused", "It, \"so\"")
            .code("file", "mode.json")
            .count("times", 2)
            .flag("kept", true);
        let line = "WARNING jarvis: It, \"so\" \
                    [event=services.state_unused file=mode.json times=2 kept=true]\n";
        assert_eq!(event.plainly(), line);
    }

    #[test]
    fn words_are_no_code() {
        for words in [
            "what the user asked",
            "",
            "a\"b",
            "caf\u{e9}",
            &"a".repeat(97),
        ] {
            let line = read(Event::new(Level::Info, "a.b", "A thing").code("name", words));
            assert_eq!(line["name"], NOT_A_CODE, "{words:?}");
        }
    }

    #[test]
    fn levels_outcomes_and_sizes_are_the_contracts() {
        let contract = contract();
        for (level, name) in Level::ALL {
            assert_eq!(level.name(), name);
            assert!(
                contract["levels"]
                    .as_array()
                    .unwrap()
                    .contains(&name.into())
            );
        }
        let outcomes = [
            Outcome::Ok,
            Outcome::Refused,
            Outcome::Failed,
            Outcome::Stopped,
            Outcome::Timeout,
            Outcome::Cut,
        ];
        assert_eq!(
            contract["outcomes"],
            Value::from(outcomes.map(Outcome::name).to_vec())
        );
        assert_eq!(contract["line_bytes"], LINE_BYTES);
        assert_eq!(
            contract["patterns"]["code"],
            format!("[A-Za-z0-9_.:/+*-]{{1,{LONGEST_CODE}}}")
        );
    }

    #[test]
    fn what_happens_all_the_time_gets_a_line_now_and_then() {
        let often = Sometimes::new();
        assert_eq!(often.at(1000), Some(1));
        assert_eq!([often.at(1000), often.at(1009)], [None, None]);
        assert_eq!(often.at(1010), Some(3));
        assert_eq!(often.at(500), Some(1), "the clock was set back");
        assert_eq!(often.rest(true), None);
        assert_eq!([often.at(501), often.at(502)], [None, None]);
        assert_eq!(often.rest(false), Some(2), "long ago by now");
        assert_eq!(often.at(seconds()), None);
        assert_eq!([often.rest(false), often.rest(true)], [None, Some(1)]);
    }

    #[test]
    fn a_time_is_written_in_utc() {
        for (seconds, written) in [
            (0, "1970-01-01T00:00:00.007Z"),
            (951_782_399, "2000-02-28T23:59:59.007Z"),
            (951_782_400, "2000-02-29T00:00:00.007Z"),
            (1_798_761_599, "2026-12-31T23:59:59.007Z"),
            (4_107_542_400, "2100-03-01T00:00:00.007Z"),
        ] {
            let at = UNIX_EPOCH + Duration::from_millis(seconds * 1000 + 7);
            assert_eq!(stamp(at), written);
        }
    }

    const FAILS: &str = "JARVIS_TEST_FAILS";

    #[test]
    fn a_file_is_named_without_the_folder_it_was_built_in() {
        for (built, named) in [
            (
                "/home/me/jarvis/cli-rs/engine/src/agent/a.rs",
                "engine/src/agent/a.rs",
            ),
            (
                "/home/me/.cargo/registry/src/index-1/tokio-1.2.3/src/a.rs",
                "tokio-1.2.3/src/a.rs",
            ),
            ("log/src/lib.rs", "log/src/lib.rs"),
            (r"C:\me\jarvis\cli-rs\log\src\lib.rs", "log/src/lib.rs"),
            ("src/lib.rs", "src/lib.rs"),
        ] {
            assert_eq!(source(built), named);
        }
    }

    /// A child process fails here, since the hook is the whole process's.
    #[test]
    fn a_panic_says_where_and_not_what() -> std::io::Result<()> {
        if std::env::var_os(FAILS).is_some() {
            quiet_panics("a-program");
            panic!("what the user asked");
        }
        let failed = Command::new(std::env::current_exe()?)
            .args([
                "--exact",
                "tests::a_panic_says_where_and_not_what",
                "--nocapture",
            ])
            .env(FAILS, "1")
            .output()?;
        let said = [failed.stdout, failed.stderr].concat();
        let said = String::from_utf8_lossy(&said);
        assert!(
            said.contains(r#""program":"a-program","file":"log/src/lib.rs","line":"#),
            "{said}"
        );
        assert!(!said.contains("what the user asked"), "{said}");
        Ok(())
    }

    /// Whoever takes the lines of a program reads JSON, whatever its own standard error shows.
    #[test]
    fn a_place_gets_json_though_the_program_logs_plain_lines() {
        let taken = Arc::new(Mutex::new(Vec::new()));
        let into = taken.clone();
        write_to(Some(Arc::new(move |line: &str| {
            into.lock().unwrap().push(line.to_owned());
        })));
        plain();
        Event::new(Level::Warning, "a.name", "Words")
            .count("times", 2)
            .write();
        write_to(None);
        let taken = taken.lock().unwrap();
        assert_eq!(taken.len(), 1);
        let line: Value = serde_json::from_str(&taken[0]).unwrap();
        assert_eq!(
            (&line["event"], &line["times"]),
            (&"a.name".into(), &2.into())
        );
    }
}
