//! `jarvisctl logs` on the JSON log files, as `jarvis/logread.py` reads and shows them.

use std::{fs, path::Path, sync::LazyLock};

use jarvis_program::pyjson;
use jarvis_settings::words;
use jiff::{Timestamp, ZonedDateTime, civil::Date, tz::TimeZone};
use regex::Regex;
use serde_json::{Map, Value};

use crate::line::Asked;

/// Without `--limit`, the newest this many.
const NEWEST: i64 = 500;
/// What a line says in a place of its own. Everything else is shown as `key=value`.
const SHOWN: [&str; 14] = [
    "ts", "level", "logger", "msg", "event", "process", "pid", "thread", "exc", "request",
    "session", "account", "channel", "source",
];

type Record = Map<String, Value>;

macro_rules! pattern {
    ($name:ident, $text:expr) => {
        static $name: LazyLock<Regex> = LazyLock::new(|| Regex::new($text).expect("a pattern"));
    };
}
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
pattern!(PYTHONS, r"[0-9]{19}|NaN|Infinity|\\u[dD][89a-fA-F]");

/// Which records are asked for.
struct Query<'a> {
    /// How many seconds back.
    since: Option<i64>,
    level: u8,
    request: Option<&'a str>,
    account: Option<&'a str>,
    process: Option<&'a str>,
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

impl<'a> Query<'a> {
    /// `None` for a value Python has to read or refuse.
    fn of(asked: &'a Asked) -> Option<Self> {
        Some(Self {
            since: asked
                .value("--since")
                .map_or(Some(None), |span| seconds(span).map(Some))?,
            level: level(&asked.value("--level").unwrap_or("debug").to_uppercase()),
            request: asked.value("--request"),
            account: asked.value("--account"),
            process: asked.value("--program"),
            limit: asked.value("--limit").map_or(Some(NEWEST), |most| {
                let plain = most.len() < 10 && most.bytes().all(|byte| byte.is_ascii_digit());
                most.parse().ok().filter(|_| plain)
            })?,
        })
    }

    fn takes(&self, record: &Record) -> bool {
        let is = |key: &str, asked: Option<&str>| {
            asked.is_none_or(|asked| record.get(key).and_then(Value::as_str) == Some(asked))
        };
        let request = || record.get("request").map(text).unwrap_or_default();
        record.get("level").map_or(0, |name| level(&text(name))) >= self.level
            && self
                .request
                .is_none_or(|start| request().starts_with(start))
            && is("account", self.account)
            && is("process", self.process)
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

/// The records in `root` that are asked for, oldest first. `None` when Python might read them
/// otherwise.
pub fn read(root: &Path, asked: &Asked) -> Option<Vec<Record>> {
    let query = Query::of(asked)?;
    let now = ZonedDateTime::now();
    let from = match query.since {
        None => None,
        Some(seconds) => {
            let from = now
                .timestamp()
                .checked_sub(jiff::SignedDuration::from_secs(seconds));
            Some(from.ok()?)
        }
    };
    // Python counts back in the offset of today.
    let first = from.map(|from| from.to_zoned_datetime(TimeZone::fixed(now.offset())).date());
    let mut kept: Vec<(Timestamp, Record)> = Vec::new();
    for path in files(root, first)? {
        let Ok(content) = fs::read(&path) else {
            continue;
        };
        for line in content.split_inclusive(|&byte| byte == b'\n') {
            let line = String::from_utf8_lossy(line);
            let Some(line) = line.strip_suffix('\n') else {
                continue;
            };
            if PYTHONS.is_match(line) {
                return None;
            }
            let record: Record = match serde_json::from_str(line) {
                Ok(record) => record,
                // A line cut by a full disk is none. One that looks whole is for Python.
                Err(_) if line.trim_end().ends_with('}') => return None,
                Err(_) => continue,
            };
            if !record.contains_key("ts") || !record.contains_key("msg") || !query.takes(&record) {
                continue;
            }
            let time = record["ts"].as_str().filter(|time| TIME.is_match(time))?;
            let time: Timestamp = time.parse().ok()?;
            if from.is_some_and(|from| time < from) {
                continue;
            }
            kept.push((time, record));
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

/// The files of the date folders from `first` on, in order. `None` for a name Python has to read.
fn files(root: &Path, first: Option<Date>) -> Option<Vec<std::path::PathBuf>> {
    let names = |folder: &Path| -> Option<Vec<String>> {
        let mut names = Vec::new();
        for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
            names.push(entry.file_name().into_string().ok()?);
        }
        names.sort();
        Some(names)
    };
    let days = names(root)?;
    if !days.iter().all(|name| name.is_ascii()) {
        return None; // digits of another script are digits to Python
    }
    let mut found = Vec::new();
    for day in days.iter().filter(|name| DAY.is_match(name)) {
        let folder = root.join(day);
        if folder.is_symlink() {
            continue;
        }
        if let Some(first) = first
            && day.parse::<Date>().map_or(true, |day| day < first)
        {
            continue;
        }
        let logs = names(&folder)?.into_iter();
        let logs = logs.filter(|name| name.trim_start_matches('.').ends_with(".jsonl"));
        found.extend(
            logs.map(|name| folder.join(name))
                .filter(|path| path.is_file()),
        );
    }
    Some(found)
}

/// What Python's `str` makes of a value.
fn text(value: &Value) -> String {
    match value {
        Value::String(words) => words.clone(),
        _ => repr(value),
    }
}

fn repr(value: &Value) -> String {
    match value {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::Number(_) => pyjson::dumps(value),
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
