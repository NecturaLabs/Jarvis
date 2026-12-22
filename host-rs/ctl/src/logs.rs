//! `jarvisctl logs` on the JSON log files, as `jarvis/logread.py` reads and shows them.

use std::{
    collections::HashMap,
    ffi::OsStr,
    fs::{self, File},
    io::{self, Read as _, Seek as _, SeekFrom, Write as _},
    path::{Path, PathBuf},
    process::ExitCode,
    sync::{Arc, atomic::AtomicBool},
    thread,
    time::Duration,
};

use jarvis_program::pyjson;
use jarvis_settings::words;
use jiff::{SignedDuration, Timestamp, ZonedDateTime, civil::Date, tz::TimeZone};
use regex::Captures;
use serde_json::{Map, Value};
use signal_hook::{consts::SIGINT, flag};

use crate::line::Asked;

/// Without `--limit`, the newest this many.
const NEWEST: i64 = 500;
/// How often the files are looked at while someone follows them.
const FOLLOW: Duration = Duration::from_millis(500);
/// What a line says in a place of its own. Everything else is shown as `key=value`.
const SHOWN: [&str; 14] = [
    "ts", "level", "logger", "msg", "event", "process", "pid", "thread", "exc", "request",
    "session", "account", "channel", "source",
];

type Record = Map<String, Value>;

/// A pattern that is read once.
macro_rules! pattern {
    ($name:ident, $text:expr) => {
        pub static $name: std::sync::LazyLock<regex::Regex> =
            std::sync::LazyLock::new(|| regex::Regex::new($text).expect("a pattern"));
    };
}
pub(crate) use pattern;
pattern!(DAY, r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}\z");
pattern!(
    TIME,
    r"\A[12][0-9]{3}-[0-9]{2}-[0-9]{2}T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](\.[0-9]{1,6})?(Z|[+-]([01][0-9]|2[0-3]):[0-5][0-9])\z"
);
pattern!(
    ESCAPE,
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b\n]*(?:\x07|\x1b\\)"
);
pattern!(
    CONTROL,
    r"[\x00-\x08\x0b-\x1f\x7f-\x{9f}\x{2028}-\x{202e}\x{2066}-\x{2069}]"
);
// Python reads these otherwise: numbers with no limit, `NaN`, half a letter.
pattern!(
    PYTHONS,
    r"[0-9]{19}|NaN|Infinity|\\u[dD][89a-fA-F]|-0[,\]}\s]"
);
// The words, numbers and texts of a line of JSON, and what a text writes with a backslash.
pattern!(
    WORD,
    r#""(?:[^"\\]|\\.)*"|NaN|-?Infinity|-?[0-9][0-9.eE+-]*"#
);
pattern!(
    ESCAPED,
    r"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|\\u[dD][89a-fA-F][0-9a-fA-F]{2}|\\."
);
/// Begins a text that stands for a number. It is no letter, and none will be.
const NUMBER: char = '\u{fdd0}';

/// Which records are asked for.
struct Query {
    /// How many seconds back.
    since: Option<i64>,
    level: u8,
    request: Option<String>,
    account: Option<String>,
    process: Option<String>,
    limit: i64,
}

fn level(name: &str) -> u8 {
    match name {
        "CRITICAL" | "FATAL" => 50,
        "ERROR" => 40,
        "WARNING" | "WARN" => 30,
        "INFO" => 20,
        "DEBUG" => 10,
        _ => 0,
    }
}

impl Query {
    /// `None` for a value Python has to read or refuse.
    fn of(asked: &Asked) -> Option<Self> {
        let text = |option| asked.value(option).map(String::from);
        Some(Self {
            since: asked
                .value("--since")
                .map_or(Some(None), |span| seconds(span).map(Some))?,
            level: level(&asked.value("--level").unwrap_or("debug").to_uppercase()),
            request: text("--request"),
            account: text("--account"),
            process: text("--program"),
            limit: asked.value("--limit").map_or(Some(NEWEST), |most| {
                let plain = most.len() < 10 && most.bytes().all(|byte| byte.is_ascii_digit());
                most.parse().ok().filter(|_| plain)
            })?,
        })
    }

    fn takes(&self, record: &Record) -> bool {
        let is = |key: &str, asked: &Option<String>| {
            asked
                .as_ref()
                .is_none_or(|asked| record.get(key).and_then(Value::as_str) == Some(asked.as_str()))
        };
        let request = || record.get("request").map(text).unwrap_or_default();
        record.get("level").map_or(0, |name| level(&text(name))) >= self.level
            && self
                .request
                .as_ref()
                .is_none_or(|start| request().starts_with(start))
            && is("account", &self.account)
            && is("process", &self.process)
    }
}

/// `30m`, `2h` or `1d` in seconds.
fn seconds(span: &str) -> Option<i64> {
    let span = span.trim_matches(' ');
    let (number, unit) = span.split_at_checked(span.len().checked_sub(1)?)?;
    let unit = match unit.to_ascii_lowercase().as_str() {
        "s" => 1,
        "m" => 60,
        "h" => 3600,
        "d" => 86400,
        _ => return None,
    };
    let number = number.trim_end_matches(' ');
    let plain = (1..8).contains(&number.len()) && number.bytes().all(|byte| byte.is_ascii_digit());
    let seconds = number.parse::<i64>().ok().filter(|_| plain)? * unit;
    (seconds > 0).then_some(seconds)
}

/// What a line of a log file says.
enum Read {
    Record(Record),
    /// No record: a line cut by a full disk, or something else.
    Nothing,
    /// Python may read it otherwise.
    Odd,
}

fn parse(line: &str) -> Read {
    if PYTHONS.is_match(line) {
        return Read::Odd;
    }
    match serde_json::from_str::<Record>(line) {
        Ok(record) if record.contains_key("ts") && record.contains_key("msg") => {
            Read::Record(record)
        }
        Err(_) if line.trim_end().ends_with('}') => Read::Odd,
        _ => Read::Nothing,
    }
}

/// When a record was written, if its time is in the form Jarvis writes.
fn when(record: &Record) -> Option<Timestamp> {
    let time = record["ts"].as_str().filter(|time| TIME.is_match(time))?;
    time.parse().ok()
}

/// The whole lines of a file from byte `begin` on.
fn lines(path: &Path, begin: u64) -> Vec<Vec<u8>> {
    let mut content = Vec::new();
    // A file that cannot be read has no lines, as for Python.
    let _ = File::open(path).and_then(|mut file| {
        file.seek(SeekFrom::Start(begin))?;
        file.read_to_end(&mut content)
    });
    let whole = content.iter().rposition(|&byte| byte == b'\n');
    content.truncate(whole.map_or(0, |last| last + 1));
    let lines = content.split_inclusive(|&byte| byte == b'\n');
    lines.map(<[u8]>::to_vec).collect()
}

/// How far each file was read.
type Seen = HashMap<PathBuf, u64>;

/// The records in `root` that are asked for, oldest first. `None` when Python might read them
/// otherwise. With `until`, each file is read as far as it says.
fn records(root: &Path, query: &Query, until: Option<&Seen>) -> Option<Vec<Record>> {
    let now = ZonedDateTime::now();
    let from = match query.since {
        None => None,
        Some(seconds) => {
            let from = now
                .timestamp()
                .checked_sub(SignedDuration::from_secs(seconds));
            Some(from.ok()?)
        }
    };
    // Python counts back in the offset of today.
    let first = from.map(|from| from.to_zoned_datetime(TimeZone::fixed(now.offset())).date());
    let days = fs::read_dir(root).into_iter().flatten().flatten();
    if !days.into_iter().all(|day| day.file_name().is_ascii()) {
        return None; // digits of another script are digits to Python
    }
    let mut kept: Vec<(Timestamp, Record)> = Vec::new();
    for path in files(root, first) {
        path.to_str()?;
        let end = until.map(|until| until.get(&path).copied().unwrap_or(0));
        let mut at = 0;
        for line in lines(&path, 0) {
            at += line.len() as u64;
            if end.is_some_and(|end| at > end) {
                break;
            }
            let record = match parse(&String::from_utf8_lossy(&line)) {
                Read::Record(record) if query.takes(&record) => record,
                Read::Odd => return None,
                _ => continue,
            };
            let time = when(&record)?;
            if from.is_none_or(|from| time >= from) {
                kept.push((time, record));
            }
        }
    }
    kept.sort_by_key(|(time, _)| *time);
    let most = usize::try_from(query.limit).ok()?;
    let over = if most > 0 {
        kept.len().saturating_sub(most)
    } else {
        0
    };
    Some(
        kept.into_iter()
            .skip(over)
            .map(|(_, record)| record)
            .collect(),
    )
}

/// The records that are asked for. `None` when Python might read them otherwise.
pub fn read(root: &Path, asked: &Asked) -> Option<Vec<Record>> {
    records(root, &Query::of(asked)?, None)
}

/// Shows the records `read` returns, then each new one as it is written, until Ctrl+C or a closed
/// pipe. What is there already is read first, so that Python can still take over.
pub fn follow(root: PathBuf, asked: &Asked) -> Option<Box<dyn FnOnce() -> ExitCode>> {
    let query = Query::of(asked)?;
    let mut seen: Seen = files(&root, None)
        .into_iter()
        .map(|path| {
            let whole = lines(&path, 0).iter().map(|line| line.len() as u64).sum();
            (path, whole)
        })
        .collect();
    let mut new = records(&root, &query, Some(&seen))?; // what comes meanwhile is new below
    Some(Box::new(move || {
        leave_on_interrupt();
        loop {
            if !new.iter().all(|record| tell(&shown(record))) {
                return ExitCode::SUCCESS;
            }
            thread::sleep(FOLLOW);
            new = fresh(&root, &query, &mut seen);
        }
    }))
}

/// Ctrl+C ends what goes on until then, and that is no failure.
fn leave_on_interrupt() {
    let always = Arc::new(AtomicBool::new(true));
    // Without it Ctrl+C still ends the program, as a failure.
    let _ = flag::register_conditional_shutdown(SIGINT, 0, always);
}

/// The records written since the last look, oldest first.
fn fresh(root: &Path, query: &Query, seen: &mut Seen) -> Vec<Record> {
    // A program may go on in its file for a moment past midnight.
    let yesterday = ZonedDateTime::now().date().yesterday().ok();
    let mut new = Vec::new();
    for path in files(root, yesterday) {
        let begin = seen.entry(path.clone()).or_insert(0);
        for line in lines(&path, *begin) {
            *begin += line.len() as u64;
            let line = String::from_utf8_lossy(&line);
            // Python cannot take over any more.
            let record = match parse(&line) {
                Read::Record(record) => Some(record),
                Read::Nothing => None,
                Read::Odd => serde_json::from_str(&mended(&line)).ok(),
            };
            new.extend(record.filter(|record: &Record| {
                record.contains_key("ts") && record.contains_key("msg") && query.takes(record)
            }));
        }
    }
    new.sort_by_key(|record| when(record).unwrap_or(Timestamp::UNIX_EPOCH));
    new
}

/// A line with what only Python takes for JSON written in another way: `NaN`, half a letter, and
/// numbers that fit into no number here.
fn mended(line: &str) -> String {
    let mend = |found: &Captures| {
        let word = &found[0];
        if word.starts_with('"') {
            let whole = |found: &Captures| match &found[0] {
                half if half.len() == 6 => "\u{fffd}".to_owned(),
                whole => whole.to_owned(),
            };
            return ESCAPED.replace_all(word, whole).into_owned();
        }
        let number = match word {
            "NaN" => "nan",
            "-0" => return "0".into(),
            _ if word.contains(['.', 'e', 'E']) || word.ends_with('y') => {
                match word.replace("Infinity", "inf").parse::<f64>() {
                    Ok(f64::INFINITY) => "inf",
                    Ok(f64::NEG_INFINITY) => "-inf",
                    _ => return word.to_owned(),
                }
            }
            _ if word.parse::<i64>().is_ok() => return word.to_owned(),
            whole => whole,
        };
        format!("\"{NUMBER}{number}\"")
    };
    WORD.replace_all(line, mend).into_owned()
}

/// Writes a line for whoever watches. Whether they still do.
pub fn tell(line: &str) -> bool {
    let mut out = io::stdout().lock();
    out.write_all(format!("{line}\n").as_bytes())
        .and_then(|()| out.flush())
        .is_ok()
}

/// The files of the date folders from `first` on, in order.
fn files(root: &Path, first: Option<Date>) -> Vec<PathBuf> {
    let inside = |folder: &Path| -> Vec<PathBuf> {
        let entries = fs::read_dir(folder).into_iter().flatten().flatten();
        let mut entries: Vec<_> = entries.map(|entry| entry.path()).collect();
        entries.sort();
        entries
    };
    let name = |path: &Path| {
        path.file_name()
            .map(OsStr::to_string_lossy)
            .map(String::from)
    };
    let mut found = Vec::new();
    for folder in inside(root) {
        let Some(day) = name(&folder).filter(|name| DAY.is_match(name) && !folder.is_symlink())
        else {
            continue;
        };
        let is_early = |first| day.parse::<Date>().map_or(true, |day| day < first);
        if first.is_some_and(is_early) {
            continue;
        }
        found.extend(inside(&folder).into_iter().filter(|path| {
            let log = |name: String| name.trim_start_matches('.').ends_with(".jsonl");
            name(path).is_some_and(log) && path.is_file()
        }));
    }
    found
}

/// What Python's `str` makes of a value.
fn text(value: &Value) -> String {
    match value {
        Value::String(words) => words.strip_prefix(NUMBER).unwrap_or(words).to_owned(),
        _ => repr(value),
    }
}

fn repr(value: &Value) -> String {
    match value {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(_) => pyjson::dumps(value),
        Value::String(words) if words.starts_with(NUMBER) => text(value),
        Value::String(words) => words::quoted(words),
        Value::Array(items) => {
            let items: Vec<_> = items.iter().map(repr).collect();
            format!("[{}]", items.join(", "))
        }
        Value::Object(items) => {
            let items = items.iter();
            let items: Vec<_> = items
                .map(|(key, item)| format!("{}: {}", words::quoted(key), repr(item)))
                .collect();
            format!("{{{}}}", items.join(", "))
        }
    }
}

/// Whether Python takes a value for yes.
fn is_something(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(yes) => *yes,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(words) => !words.is_empty(),
        Value::Array(items) => !items.is_empty(),
        Value::Object(items) => !items.is_empty(),
    }
}

/// A record as people read it: when, how bad, where, what, and what it is about.
pub fn shown(record: &Record) -> String {
    let given = |key: &str| {
        record
            .get(key)
            .filter(|value| is_something(value))
            .map(text)
    };
    let or = |key: &str, other: &str| record.get(key).map_or_else(|| other.to_owned(), text);
    let time = or("ts", "");
    let place = given("event")
        .or_else(|| given("logger"))
        .unwrap_or_else(|| "?".into());
    let part =
        |from: usize, to: usize| -> String { time.chars().skip(from).take(to - from).collect() };
    let (day, hour) = (part(0, 10), part(11, 19));
    let mut said = format!(
        "{day} {hour} {} {place}: {}",
        or("level", "?"),
        or("msg", "")
    );
    let more = record
        .iter()
        .filter(|(key, _)| !SHOWN.contains(&key.as_str()));
    let more: Vec<_> = more
        .map(|(key, value)| format!("{key}={}", text(value)))
        .collect();
    if !more.is_empty() {
        said += &format!(" ({})", more.join(" "));
    }
    let process = given("process");
    if let Some(request) = given("request") {
        let route: Vec<_> = ["channel", "source"]
            .into_iter()
            .filter_map(given)
            .collect();
        let route = Some(route.join("/")).filter(|route| !route.is_empty());
        let named = [
            process,
            Some("request".into()),
            Some(request),
            route,
            given("account"),
        ];
        let named: Vec<_> = named.into_iter().flatten().collect();
        said += &format!(" [{}]", named.join(" "));
    } else if let Some(process) = process {
        said += &format!(" [{process}]");
    }
    if let Some(broken) = given("exc") {
        said = format!("{said}\n{broken}");
    }
    let said = ESCAPE.replace_all(&said, "");
    let said = CONTROL.replace_all(&said, "\u{fffd}");
    // No line after the first may look like a record of its own.
    said.trim_end().replace('\n', "\n  ")
}
