//! The log lines of the engine and of its tools, from their standard error. The half of
//! `jarvis_host/childlog.py` for a sandboxed program, in Rust.
//!
//! What a sandboxed program says is text that a user's commands may have written. Of its lines only
//! the events and fields that `sandboxed` in `contracts/logs.json` names are kept, with a message
//! from here. It gets the labels of its request from here as well, and may say so much and no more.

use std::{
    collections::HashMap,
    io,
    os::fd::OwnedFd,
    path::{Component, Path, PathBuf},
    sync::{LazyLock, Mutex, PoisonError},
    time::{Duration, Instant},
};

use jarvis_contracts::{Json, TEXTS};
use jarvis_program::log::{Event, Level};
use jarvis_secrets::masked;
use regex_lite::Regex;
use rustix::pipe::{PipeFlags, fcntl_setpipe_size, pipe_with};
use serde_json::{Map, Value};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncReadExt as _, BufReader},
    net::unix::pipe::Receiver,
    task::JoinHandle,
    time::timeout,
};

const LOGS: Json = Json::new(include_str!("../../../../contracts/logs.json"));
const SAID: Json = TEXTS.at("child_log");
const LEFT_OUT: &str = SAID.at("left_out").words();
const LOGGED: &str = SAID.at("logged").words();
const THEIRS: Json = LOGS.at("sandboxed");
/// The events, codes and numbers that such a program may say.
const EVENTS: [&str; 14] = THEIRS.at("events").list();
const CODES: [&str; 15] = THEIRS.at("codes").list();
const NUMBERS: [&str; 38] = THEIRS.at("numbers").list();
const OUTCOMES: [&str; 6] = LOGS.at("outcomes").list();
/// What a program may be ahead of this one.
const PIPE_BYTES: usize = 256 * 1024;
const LONGEST_LINE: u64 = 4 * 4096;
/// What one program may say in all.
const MOST_LINES: usize = 5000;
const MOST_BYTES: usize = 4 * 1024 * 1024;
/// What the programs of one account may say in so long: the journal drops everybody's lines when
/// there are too many.
const PACE: (usize, Duration) = (1000, Duration::from_secs(30));
const MOST_FIELDS: usize = 24;
const MOST_NUMBER: f64 = 9_007_199_254_740_992.0;
/// For the last lines, once a program has ended.
const ENDS: Duration = Duration::from_millis(500);

fn pattern(pattern: &str) -> Regex {
    Regex::new(pattern).expect("it is a constant")
}

static CODE: LazyLock<Regex> =
    LazyLock::new(|| pattern(r"\A(?:[A-Za-z][A-Za-z0-9_-]{0,47}|[0-9]{1,4}(?:\.[0-9]{1,4}){2})\z"));
/// Where a Rust program failed.
static FILE: LazyLock<Regex> =
    LazyLock::new(|| pattern(r"\A[a-z-]{1,20}(?:/[a-z_]{1,20}){1,4}\.rs\z"));
/// A line of a Python program's error, and what kind of error it was.
static AT: LazyLock<Regex> =
    LazyLock::new(|| pattern(r#"\A  File "([A-Za-z0-9_./@+-]{1,300})", line ([0-9]{1,7}), in "#));
static KIND: LazyLock<Regex> = LazyLock::new(|| {
    pattern(r"\A([A-Z][A-Za-z0-9_]{0,60}(?:Error|Exception|Exit|Interrupt|Timeout))(?:[ :]|\z)")
});
static LAUNCHER: LazyLock<Regex> =
    LazyLock::new(|| pattern(r"\A(?:(bwrap|systemd-run|prlimit): |Failed to start transient )"));

/// Lines an account logged since when.
static PACED: Mutex<Option<(Instant, HashMap<String, usize>)>> = Mutex::new(None);

fn may_log(account: &str) -> bool {
    let mut said = PACED.lock().unwrap_or_else(PoisonError::into_inner);
    let (began, lines) = said.get_or_insert_with(|| (Instant::now(), HashMap::new()));
    if began.elapsed() >= PACE.1 {
        *began = Instant::now();
        lines.clear();
    }
    let lines = lines.entry(account.to_owned()).or_default();
    *lines += 1;
    *lines <= PACE.0
}

/// Which program says it, and for whom.
#[derive(Clone, Debug)]
pub struct Speaker {
    pub program: &'static str,
    pub request: String,
    pub account: String,
    /// Where its Python modules are, if it has any: a name counts as one of them when it is there.
    pub modules: Option<PathBuf>,
}

/// The standard error of one program.
pub struct ChildLog(JoinHandle<()>);

impl ChildLog {
    /// Returns also what to give the program as its standard error.
    pub fn new(of: Speaker) -> io::Result<(Self, OwnedFd)> {
        let (read, write) = pipe_with(PipeFlags::CLOEXEC | PipeFlags::NONBLOCK)?;
        let _ = fcntl_setpipe_size(&write, PIPE_BYTES); // the user may not have so much
        let lines = BufReader::new(Receiver::from_owned_fd(read)?);
        Ok((Self(tokio::spawn(listens(lines, of))), write))
    }

    /// Takes the last lines of the program, which has ended.
    pub async fn close(self) {
        let Self(mut listens) = self;
        if timeout(ENDS, &mut listens).await.is_err() {
            listens.abort();
        }
    }
}

async fn listens(mut from: BufReader<Receiver>, of: Speaker) {
    let mut taker = Taker::new(of);
    let mut line = Vec::new();
    while next(&mut from, &mut line).await {
        if let Some(event) = taker.take(&line) {
            event.write();
        }
    }
    if taker.left_out > 0 {
        Event::new(Level::Warning, "logs.dropped", LEFT_OUT)
            .code("program", taker.of.program)
            .count("lines", taker.left_out)
            .write();
    }
}

/// Reads the next line, or as much of it as a line may have. False when there are no more.
async fn next(from: &mut BufReader<Receiver>, line: &mut Vec<u8>) -> bool {
    line.clear();
    let mut from = from.take(LONGEST_LINE);
    matches!(from.read_until(b'\n', line).await, Ok(1..))
}

struct Taker {
    of: Speaker,
    /// It started. What came before is of the programs that start it.
    is_there: bool,
    lines: usize,
    bytes: usize,
    left_out: u64,
}

impl Taker {
    fn new(of: Speaker) -> Self {
        Self {
            of,
            is_there: false,
            lines: 0,
            bytes: 0,
            left_out: 0,
        }
    }

    /// What of a line goes into the log.
    fn take(&mut self, line: &[u8]) -> Option<Event> {
        let line = line.trim_ascii();
        if line.is_empty() {
            return None;
        }
        self.lines += 1;
        self.bytes += line.len();
        let event =
            if self.lines > MOST_LINES || self.bytes > MOST_BYTES || !may_log(&self.of.account) {
                None
            } else {
                match serde_json::from_slice::<Map<String, Value>>(line) {
                    Ok(said) => Some(self.checked(&said)),
                    Err(_) => self.launcher(line),
                }
            };
        self.is_there |= event.is_some();
        self.left_out += u64::from(event.is_none());
        event
    }

    fn event(&self, level: Level, name: &'static str, message: &'static str) -> Event {
        let event = Event::new(level, name, message).request(&self.of.request);
        event.code("account", &self.of.account)
    }

    /// Why the sandbox did not start, which only the first line can say.
    fn launcher(&self, line: &[u8]) -> Option<Event> {
        let line = String::from_utf8_lossy(line);
        let found = LAUNCHER.captures(&line).filter(|_| !self.is_there)?;
        let of = found.get(1).map_or("systemd-run", |of| of.as_str());
        let words = "The sandbox was not started";
        let event = self.event(Level::Warning, "program.output", words);
        let event = event.code("program", of);
        // The system's own words for the error at the end, by their number.
        let why = line.rsplit(": ").next().unwrap_or_default();
        let number = (1..200).find(|number| {
            let own = io::Error::from_raw_os_error(*number).to_string();
            own.strip_suffix(&format!(" (os error {number})")) == Some(why)
        });
        Some(match number {
            Some(number) => event.error(format!("errno-{number}")),
            None => event,
        })
    }

    fn checked(&self, said: &Map<String, Value>) -> Event {
        let word = |name: &str| said.get(name).and_then(Value::as_str);
        let level = match word("level") {
            Some("DEBUG") => Level::Debug,
            Some("WARNING") => Level::Warning,
            Some("ERROR" | "CRITICAL") => Level::Error,
            _ => Level::Info,
        };
        let name = EVENTS.into_iter().find(|name| word("event") == Some(name));
        let mut event = match name {
            Some(name) => {
                let words = LOGS.at("events").at(name).words();
                let words = words.split_once(':').map_or(words, |(words, _)| words);
                self.event(level, name, words)
            }
            None => self.event(level, "program.output", LOGGED),
        };
        if let Some(logger) = word("logger").filter(|logger| self.is_ours(logger)) {
            event = event.code("logger", logger);
        }
        let mut fields = 0;
        for (key, value) in said {
            if fields == MOST_FIELDS {
                break;
            }
            let is_said;
            (event, is_said) = self.field(event, key, value);
            fields += usize::from(is_said);
        }
        match word("exc") {
            Some(error) => self.error(event, error),
            None => event,
        }
    }

    /// Adds a field when such a program may say it, and returns whether it may.
    fn field(&self, event: Event, key: &str, value: &Value) -> (Event, bool) {
        let named = |names: &[&'static str]| names.iter().find(|name| **name == key).copied();
        if let (Some(name), Some(number)) = (named(&NUMBERS), value.as_f64()) {
            if number.abs() >= MOST_NUMBER {
                return (event, false);
            }
            let event = match value.as_i64() {
                Some(whole) => event.whole(name, whole),
                None => event.part(name, number),
            };
            return (event, true);
        }
        if let (Some(name), Some(is_so)) = (named(&NUMBERS), value.as_bool()) {
            return (event.flag(name, is_so), true);
        }
        let (Some(name), Some(word)) = (named(&CODES), value.as_str()) else {
            return (event, false);
        };
        let may = match name {
            "program" => word == self.of.program,
            "outcome" => OUTCOMES.contains(&word),
            "file" => FILE.is_match(word),
            // A token has the look of a code, too.
            _ => CODE.is_match(word) && masked(word) == word,
        };
        if may {
            (event.code(name, word), true)
        } else {
            (event, false)
        }
    }

    /// Where a Python program failed and with which kind of error, without its message.
    fn error(&self, event: Event, error: &str) -> Event {
        let modules = self.of.modules.as_deref();
        let mut places = error.lines().filter_map(|line| {
            let found = AT.captures(line)?;
            let file = own_file(modules?, Path::new(&found[1]))?;
            Some((file, found[2].parse().ok()?))
        });
        let event = match places.next_back() {
            Some((file, line)) => event.code("file", file.display()).count("at_line", line),
            None => event,
        };
        let mut kinds = error.lines().filter_map(|line| KIND.captures(line));
        match kinds.next_back() {
            Some(kind) => event.error(&kind[1]),
            None => event,
        }
    }

    /// Whether it is the name of a module of Jarvis. Nothing else can be told from words.
    fn is_ours(&self, name: &str) -> bool {
        let is_plain = name
            .bytes()
            .all(|it| it.is_ascii_alphanumeric() || b"._".contains(&it));
        if !is_plain || name.split('.').any(str::is_empty) {
            return false;
        }
        let parts = name.split('.').collect::<PathBuf>();
        let modules = self.of.modules.as_deref();
        modules.is_some_and(|modules| {
            own_file(modules, &parts.with_extension("py")).is_some()
                || own_file(modules, &parts.join("__init__.py")).is_some()
        })
    }
}

/// A file of Jarvis's own packages below `modules`, from the package on.
fn own_file(modules: &Path, file: &Path) -> Option<PathBuf> {
    let parts: Vec<_> = file.components().collect();
    let is_package = |part: &Component<'_>| {
        [
            Component::Normal("jarvis".as_ref()),
            Component::Normal("jarvis_host".as_ref()),
        ]
        .contains(part)
    };
    let start = parts.iter().rposition(is_package)?;
    let own: PathBuf = parts[start..].iter().collect();
    let is_plain = parts[start..]
        .iter()
        .all(|part| matches!(part, Component::Normal(_)));
    (is_plain && modules.join(&own).is_file()).then_some(own)
}

#[cfg(test)]
mod tests {
    use std::{fs, io::Write as _};

    use jarvis_system::folder::Private;
    use serde_json::json;
    use tokio::{io::AsyncWriteExt as _, net::unix::pipe::Sender};

    use super::*;

    fn taker(modules: Option<&Path>) -> Taker {
        Taker::new(Speaker {
            program: "web-tools",
            request: "0123abcd".to_owned(),
            // The pace is each account's own.
            account: format!("{:?}", std::thread::current().id()),
            modules: modules.map(Path::to_owned),
        })
    }

    /// What of a line is logged, but for the time and the labels.
    fn logged(taker: &mut Taker, line: &str) -> anyhow::Result<Value> {
        let Some(event) = taker.take(line.as_bytes()) else {
            return Ok(Value::Null);
        };
        let mut said: Map<String, Value> = serde_json::from_str(&format!("{event}}}"))?;
        assert_eq!(said.remove("request"), Some("0123abcd".into()));
        for label in ["ts", "account"] {
            assert!(said.remove(label).is_some());
        }
        Ok(said.into())
    }

    #[test]
    fn only_what_the_contract_names_is_kept_of_a_line() -> anyhow::Result<()> {
        let mut taker = taker(None);
        for (line, kept) in [
            (
                json!({
                    "event": "tool.call.ended", "msg": "my secret", "level": "WARNING",
                    "request": "ffffffff", "account": "someone", "outcome": "ok",
                    "duration_ms": 12, "tool": "web_search", "query": "herons", "chars": -1,
                    "ok": true, "seconds": 1.23456, "tokens": 1e300, "reason": "a sentence",
                    "file": "engine/src/agent.rs", "program": "web-tools",
                }),
                json!({
                    "level": "WARNING", "event": "tool.call.ended", "msg": "A tool call ended",
                    "outcome": "ok", "duration_ms": 12, "tool": "web_search", "chars": -1,
                    "ok": true, "seconds": 1.235, "file": "engine/src/agent.rs",
                    "program": "web-tools",
                }),
            ),
            (
                json!({
                    "event": "herons.are.grey", "level": "CRITICAL", "program": "other",
                    "outcome": "herons", "file": "/home/me/herons.txt", "logger": "jarvis.herons",
                    "tool": format!("ghp_{}", "a1B2".repeat(9)),
                }),
                json!({
                    "level": "ERROR", "event": "program.output",
                    "msg": LOGGED,
                }),
            ),
        ] {
            let mut said = logged(&mut taker, &line.to_string())?;
            if line["outcome"] == "ok" {
                let words = LOGS.at("events").at("tool.call.ended").words();
                assert!(
                    words.starts_with(said["msg"].as_str().unwrap_or("-")),
                    "{said}"
                );
                said["msg"] = "A tool call ended".into();
            }
            assert_eq!(said, kept);
        }
        Ok(())
    }

    #[test]
    fn an_error_says_where_it_was_and_not_what() -> anyhow::Result<()> {
        let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
        let module = place.path().join("jarvis_host/webchat/toolhost.py");
        fs::create_dir_all(module.parent().unwrap_or(&module))?;
        fs::write(&module, "")?;
        let mut taker = taker(Some(place.path()));
        let error = "Traceback (most recent call last):\n\
             \x20 File \"/jarvis/src/jarvis_host/webchat/toolhost.py\", line 7, in serve\n\
             \x20 File \"/workspace/jarvis_host/herons.py\", line 9, in herons\n\
             ValueError: my secret";
        let line = json!({"logger": "jarvis_host.webchat.toolhost", "exc": error});
        let said = logged(&mut taker, &line.to_string())?;
        assert_eq!(said["logger"], "jarvis_host.webchat.toolhost");
        assert_eq!(said["file"], "jarvis_host/webchat/toolhost.py");
        assert_eq!(
            (&said["at_line"], &said["error"]),
            (&json!(7), &json!("ValueError"))
        );
        for name in [
            "jarvis_host.herons",
            "jarvis_host/webchat/toolhost",
            "..jarvis_host",
            "jarvis_host..webchat.toolhost",
            "",
        ] {
            let said = logged(&mut taker, &json!({"logger": name}).to_string())?;
            assert_eq!(said.get("logger"), None, "{name}");
        }
        Ok(())
    }

    #[test]
    fn a_sandbox_that_does_not_start_says_why_once() -> anyhow::Result<()> {
        let mut taker = taker(None);
        assert_eq!(logged(&mut taker, "herons are grey")?, Value::Null);
        let said = logged(
            &mut taker,
            "bwrap: Can't find source path /home/me/x: No such file or directory",
        )?;
        assert_eq!(
            (&said["program"], &said["error"]),
            (&json!("bwrap"), &json!("errno-2"))
        );
        assert_eq!(logged(&mut taker, "bwrap: again")?, Value::Null);
        assert_eq!(taker.left_out, 2);
        // A path may hold any byte.
        let mut taker = self::taker(None);
        let line = b"bwrap: Can't find source path /home/me/\xff: No such file or directory";
        let said = taker.take(line).map(|event| event.to_string());
        assert!(said.is_some_and(|said| said.contains("errno-2")));
        Ok(())
    }

    #[test]
    fn a_program_says_only_so_much() -> anyhow::Result<()> {
        let mut taker = taker(None);
        for _ in 0..PACE.0 {
            assert!(taker.take(b"{}").is_some());
        }
        assert!(taker.take(b"{}").is_none());
        taker.of.account.push_str(" and another");
        assert!(taker.take(b"{}").is_some());
        taker.bytes = MOST_BYTES;
        assert!(taker.take(b"{}").is_none());
        (taker.bytes, taker.lines) = (0, MOST_LINES);
        assert!(taker.take(b"{}").is_none());
        Ok(())
    }

    #[test]
    fn a_line_says_only_so_many_things() -> anyhow::Result<()> {
        let all: Map<_, _> = NUMBERS
            .map(|name| (name.to_owned(), 1.into()))
            .into_iter()
            .collect();
        let said = logged(&mut taker(None), &Value::from(all).to_string())?;
        let numbers = NUMBERS.iter().filter(|name| said.get(**name).is_some());
        assert_eq!(numbers.count(), MOST_FIELDS);
        Ok(())
    }

    #[tokio::test]
    async fn a_line_without_an_end_is_read_in_pieces() -> anyhow::Result<()> {
        let (read, write) = pipe_with(PipeFlags::CLOEXEC | PipeFlags::NONBLOCK)?;
        let mut write = Sender::from_owned_fd(write)?;
        // A pipe has little room while the user has many others open, so it is read meanwhile.
        let written = tokio::spawn(async move {
            write.write_all(&[b'x'; 40_000]).await?;
            write.write_all(b"\n{}\n").await
        });
        let mut from = BufReader::new(Receiver::from_owned_fd(read)?);
        let (mut line, mut sizes) = (Vec::new(), Vec::new());
        while next(&mut from, &mut line).await {
            sizes.push(line.len());
        }
        written.await??;
        assert_eq!(sizes, [16384, 16384, 7233, 3]);
        Ok(())
    }

    #[tokio::test]
    async fn an_end_that_stays_open_holds_up_nobody() -> anyhow::Result<()> {
        let (log, _end) = ChildLog::new(taker(None).of)?;
        assert!(timeout(Duration::from_secs(15), log.close()).await.is_ok());
        Ok(())
    }

    #[tokio::test]
    async fn a_program_never_waits_for_its_log() -> anyhow::Result<()> {
        let (log, end) = ChildLog::new(taker(None).of)?;
        let mut end = std::fs::File::from(end);
        // Nobody reads while this thread is busy.
        let full = (0..PIPE_BYTES).find_map(|_| end.write(&[b'x'; 4096]).err());
        assert_eq!(
            full.map(|error| error.kind()),
            Some(io::ErrorKind::WouldBlock)
        );
        drop(end);
        log.close().await;
        Ok(())
    }
}
