//! The audit log: one JSON line for each event, by the rules of `contracts/audit.json`.
//!
//! `jarvis/audit.py` writes the same log for the Python programs, and `contracts/cases/audit.json`
//! holds both to the same lines. Each writer holds the file's lock while it looks at the size, moves
//! a full log aside and writes, so that two never do so at once.
use crate::storage::{Dir, Lease, absent, inspect, invalid};
use jarvis_contracts::AUDIT;
use jiff::{SignedDuration, Timestamp, civil::DateTime, tz::TimeZone};
use serde_json::{Map, Value, json};
use std::{
    io::{self, Write},
    path::Path,
    time::{Duration, Instant},
};

const NAME: &str = "audit.jsonl";
const TIME: &str = AUDIT.at("time").words();
const OLDER_TIME: &str = AUDIT.at("older_time").words();
const TEXT_FIELDS: [&str; 5] = AUDIT.at("text_fields").list();
const ARGUMENTS: &str = AUDIT.at("arguments_field").words();
const LOG_BYTES: u64 = AUDIT.at("log_bytes").whole() as u64;
const OLDER_LOGS: usize = AUDIT.at("older_logs").whole();
const WAIT: Duration = Duration::from_secs(AUDIT.at("lock_wait_s").whole() as u64);
const LINES_LOOKED_AT: usize = AUDIT.at("lines_looked_at").whole();
/// How much of a log is read to find when it began.
const HEAD_BYTES: usize = 1 << 20;
/// The most of an older log that is read to take its old events out.
const READ_BYTES: usize = 16 * AUDIT.at("log_bytes").whole();

/// What the user's settings say of the log (`[privacy]`).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Rules {
    /// Events older than this are deleted; 0 keeps them for ever.
    pub keep_days: u32,
    /// Whether words are kept only as their length and SHA-256.
    pub digest: bool,
}

/// The log of the state folder `state`.
pub struct AuditLog<'a> {
    pub state: &'a Path,
    pub rules: Rules,
}

impl AuditLog<'_> {
    /// Open the log before an action, which must not run when it could not be recorded.
    pub fn ready(&self) -> io::Result<()> {
        open(&Dir::open(self.state, true)?).map(drop)
    }

    /// Write one event.
    pub fn record(&self, event: &Value) -> io::Result<()> {
        self.write(event, Timestamp::now(), LOG_BYTES).map(drop)
    }

    /// Write what became of an action, and wait until it is on the disk.
    pub fn record_action(&self, receipt: &Value) -> io::Result<()> {
        self.write(receipt, Timestamp::now(), LOG_BYTES)?
            .0
            .sync_data()
    }

    fn write(&self, event: &Value, now: Timestamp, most: u64) -> io::Result<Lease> {
        let line = line(entry(event, now, self.rules.digest))?;
        let dir = Dir::open(self.state, true)?;
        let mut log = open(&dir)?;
        // Another writer may have filled the new log before this one has its lock.
        loop {
            let size = inspect(&log.0)?.size;
            if size == 0 || size + line.len() as u64 <= most {
                break;
            }
            rotate(&dir)?;
            self.expire_older(&dir, now);
            log = open(&dir)?;
        }
        log.0.write_all(&line)?;
        Ok(log)
    }

    /// The newest event that has every field of `wanted`, such as `{"event": "update"}`, also from
    /// the older logs. A log or a line that cannot be read holds none.
    pub fn last(&self, wanted: &Map<String, Value>) -> Option<Value> {
        let dir = Dir::open(self.state, false).ok()?;
        files().find_map(|name| {
            let data = dir.head(&name, READ_BYTES).ok()?;
            data.rsplit(|&byte| byte == b'\n').find_map(|line| {
                let event: Value = serde_json::from_slice(line).ok()?;
                let same = |(name, value): (&String, &Value)| event.get(name) == Some(value);
                wanted.iter().all(same).then_some(event)
            })
        })
    }

    /// Delete the events older than `keep_days`. A current log that begins with one is moved aside
    /// first, so a window that follows the log never sees it rewritten.
    pub fn expire(&self) -> io::Result<()> {
        self.expire_at(Timestamp::now())
    }

    fn expire_at(&self, now: Timestamp) -> io::Result<()> {
        if self.rules.keep_days == 0 || !self.state.is_dir() {
            return Ok(());
        }
        let dir = Dir::open(self.state, false)?;
        if !files().any(|name| dir.metadata(&name).is_ok()) {
            return Ok(());
        }
        let _held = open(&dir)?;
        let first = first_written(&dir.head(NAME, HEAD_BYTES)?);
        if first.is_some_and(|first| first < self.cutoff(now)) {
            rotate(&dir)?;
        }
        self.expire_older(&dir, now);
        Ok(())
    }

    fn cutoff(&self, now: Timestamp) -> Timestamp {
        let days = SignedDuration::from_hours(24 * i64::from(self.rules.keep_days));
        now.checked_sub(days).unwrap_or(Timestamp::MIN)
    }

    /// Take the old events out of the older logs. One that cannot be changed is left.
    fn expire_older(&self, dir: &Dir, now: Timestamp) {
        if self.rules.keep_days == 0 {
            return;
        }
        let cutoff = self.cutoff(now);
        for name in (1..=OLDER_LOGS).map(older) {
            let Ok(head) = dir.head(&name, HEAD_BYTES) else {
                continue;
            };
            if first_written(&head).is_none_or(|first| first >= cutoff) {
                continue;
            }
            let Ok((data, _)) = dir.read(&name, READ_BYTES) else {
                continue;
            };
            let kept = written_since(&data, cutoff);
            let _ = if kept.is_empty() {
                dir.remove(&name)
            } else {
                dir.private(&name, &kept)
            };
        }
    }
}

/// Every file the log can have: itself, then the older ones, the newest first.
pub fn files() -> impl Iterator<Item = String> {
    std::iter::once(NAME.to_owned()).chain((1..=OLDER_LOGS).map(older))
}

fn older(number: usize) -> String {
    format!("{NAME}.{number}")
}

/// The log, private and locked. When another writer moved it aside meanwhile, the new one.
fn open(dir: &Dir) -> io::Result<Lease> {
    let until = Instant::now() + WAIT;
    loop {
        match dir.lock_file(NAME) {
            Ok(file) => {
                let log = Lease(file);
                let info = inspect(&log.0)?;
                if !info.single {
                    return Err(invalid());
                }
                if absent(dir.metadata(NAME))?.is_some_and(|now| now.id == info.id) {
                    return Ok(log);
                }
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {}
            Err(error) => return Err(error),
        }
        if Instant::now() >= until {
            return Err(io::ErrorKind::WouldBlock.into());
        }
    }
}

/// Move each older log one place on, the oldest dropped, then the log itself.
fn rotate(dir: &Dir) -> io::Result<()> {
    for number in (1..OLDER_LOGS).rev() {
        absent(dir.rename(&older(number), &older(number + 1)))?;
    }
    dir.rename(NAME, &older(1))
}

/// One line of the log. The time comes first, in whatever order the other names are kept.
fn line(mut entry: Map<String, Value>) -> serde_json::Result<Vec<u8>> {
    let time = json!({TIME: entry.remove(TIME)}).to_string();
    let rest = serde_json::to_string(&entry)?;
    let between = if entry.is_empty() { "" } else { "," };
    let time = time.trim_end_matches('}');
    Ok(format!("{time}{between}{}\n", &rest[1..]).into_bytes())
}

/// The event as it is written: with its time, secrets masked, and words as a digest when the user
/// wants that. The names of the event's own fields say nothing of what they hold: `authorization`
/// tells whether an action was allowed.
fn entry(event: &Value, now: Timestamp, digest: bool) -> Map<String, Value> {
    let mut kept = Map::new();
    kept.insert(
        TIME.to_owned(),
        now.strftime("%Y-%m-%dT%H:%M:%S%.6f+00:00")
            .to_string()
            .into(),
    );
    for (name, value) in event.as_object().into_iter().flatten() {
        let value = jarvis_secrets::masked_value(value, &jarvis_secrets::masked);
        match value.as_str() {
            Some(words) if digest && TEXT_FIELDS.contains(&name.as_str()) => {
                let digested = digest_of(words);
                let chars = match name.as_str() {
                    "text" => "chars".to_owned(),
                    name => format!("{name}_chars"),
                };
                kept.insert(format!("{name}_sha256"), digested["sha256"].clone());
                kept.insert(chars, digested["chars"].clone());
            }
            _ if digest && name == ARGUMENTS => {
                kept.insert(name.clone(), digested(&value));
            }
            _ => {
                kept.insert(name.clone(), value);
            }
        }
    }
    kept
}

fn digest_of(words: &str) -> Value {
    json!({"sha256": crate::digest(words), "chars": words.chars().count()})
}

fn digested(value: &Value) -> Value {
    match value {
        Value::String(words) => digest_of(words),
        Value::Array(items) => items.iter().map(digested).collect(),
        Value::Object(fields)
            if fields.len() == 2
                && fields.contains_key("sha256")
                && fields.contains_key("chars") =>
        {
            value.clone() // a digest already
        }
        Value::Object(fields) => fields
            .iter()
            .map(|(name, item)| (name.clone(), digested(item)))
            .collect::<Map<_, _>>()
            .into(),
        other => other.clone(),
    }
}

/// When the event on a line was written, None when it cannot be read. Older clients wrote it under
/// another name, as text or in seconds since 1970.
fn written_at(line: &[u8]) -> Option<Timestamp> {
    let event: Value = serde_json::from_slice(line).ok()?;
    let said = event.get(TIME).or_else(|| event.get(OLDER_TIME))?;
    if let Some(seconds) = said.as_f64() {
        return Timestamp::from_duration(SignedDuration::try_from_secs_f64(seconds).ok()?).ok();
    }
    let said = said.as_str()?;
    let plain = || {
        Some(
            said.parse::<DateTime>()
                .ok()?
                .to_zoned_datetime(TimeZone::UTC)
                .ok()?
                .timestamp(),
        )
    };
    said.parse().ok().or_else(plain)
}

fn lines(data: &[u8]) -> impl Iterator<Item = &[u8]> {
    data.split_inclusive(|&byte| byte == b'\n')
}

/// When the first event was written whose time can be read. A log is in the order it was written.
fn first_written(data: &[u8]) -> Option<Timestamp> {
    lines(data).take(LINES_LOOKED_AT).find_map(written_at)
}

/// The events from `cutoff` on, and those whose time cannot be read.
fn written_since(data: &[u8], cutoff: Timestamp) -> Vec<u8> {
    lines(data)
        .filter(|line| written_at(line).is_none_or(|when| when >= cutoff))
        .flatten()
        .copied()
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    const DIGEST: Rules = Rules {
        keep_days: 0,
        digest: true,
    };

    fn read(dir: &Path, name: &str) -> String {
        std::fs::read_to_string(dir.join(name)).unwrap_or_default()
    }

    /// `tests/test_audit_cases.py` holds `jarvis/audit.py` to the same file.
    #[test]
    fn events_are_written_and_expire_as_the_shared_cases_say() {
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/audit.json")).unwrap();
        let now: Timestamp = cases["now"].as_str().unwrap().parse().unwrap();
        for case in cases["events"].as_array().unwrap() {
            assert_eq!(Value::from(entry(&case["event"], now, false)), case["full"]);
            assert_eq!(
                Value::from(entry(&case["event"], now, true)),
                case["digest"]
            );
        }
        for case in cases["times"].as_array().unwrap() {
            let line = case["line"].as_str().unwrap();
            let when = case["when"].as_str().map(|when| when.parse().unwrap());
            assert_eq!(written_at(line.as_bytes()), when, "{line}");
        }
        for case in cases["logs"].as_array().unwrap() {
            let state = tempfile::tempdir().unwrap();
            for (name, lines) in case["before"].as_object().unwrap() {
                std::fs::write(state.path().join(name), lines.as_str().unwrap()).unwrap();
            }
            let log = AuditLog {
                state: state.path(),
                rules: Rules {
                    keep_days: case["keep_days"].as_u64().unwrap() as u32,
                    digest: false,
                },
            };
            match case["add"].as_object() {
                None => log.expire_at(now).unwrap(),
                Some(event) => {
                    let most = case["log_bytes"].as_u64().unwrap();
                    drop(log.write(&event.clone().into(), now, most).unwrap());
                }
            }
            // Two programs write the same event with their own spaces and order.
            let events = |lines: &str| -> Vec<Value> {
                let read = |line| serde_json::from_str(line).unwrap_or(Value::from(line));
                lines.lines().map(read).collect()
            };
            for name in files() {
                let after = case["after"][&name].as_str();
                assert_eq!(state.path().join(&name).exists(), after.is_some(), "{case}");
                let now = events(&read(state.path(), &name));
                assert_eq!(now, events(after.unwrap_or_default()), "{case}");
            }
        }
    }

    #[test]
    fn the_newest_event_is_found_as_the_shared_cases_say() {
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/audit.json")).unwrap();
        for case in cases["last"].as_array().unwrap() {
            let state = tempfile::tempdir().unwrap();
            for (name, lines) in case["before"].as_object().unwrap() {
                std::fs::write(state.path().join(name), lines.as_str().unwrap()).unwrap();
            }
            let log = AuditLog {
                state: state.path(),
                rules: Rules::default(),
            };
            let found = log.last(case["wanted"].as_object().unwrap());
            assert_eq!(found.unwrap_or_default(), case["found"], "{case}");
        }
    }

    #[test]
    fn a_line_begins_with_its_time() {
        let state = tempfile::tempdir().unwrap();
        let log = AuditLog {
            state: state.path(),
            rules: Rules::default(),
        };
        log.record(&json!({"event": "e", "a": null, "z": "}"}))
            .unwrap();
        log.record(&json!({})).unwrap();
        let written = read(state.path(), NAME);
        assert_eq!(written.lines().count(), 2);
        for line in written.lines() {
            assert!(line.starts_with("{\"ts\":\"2"), "{line}");
            assert!(serde_json::from_str::<Value>(line).is_ok(), "{line}");
        }
        let last = log
            .last(json!({"event": "e"}).as_object().unwrap())
            .unwrap();
        assert_eq!((&last["a"], &last["z"]), (&Value::Null, &json!("}")));
    }

    #[test]
    fn writers_at_once_lose_no_event_while_the_log_is_moved_aside() {
        let state = tempfile::tempdir().unwrap();
        let log = AuditLog {
            state: state.path(),
            rules: DIGEST,
        };
        std::thread::scope(|scope| {
            for writer in 0..4 {
                let log = &log;
                scope.spawn(move || {
                    for number in 0..25 {
                        let event = json!({"event": "fixture", "id": writer * 25 + number});
                        drop(log.write(&event, Timestamp::now(), 2000).unwrap());
                    }
                });
            }
        });
        let all: String = files().map(|name| read(state.path(), &name)).collect();
        let mut ids: Vec<_> = all
            .lines()
            .map(|line| serde_json::from_str::<Value>(line).unwrap()["id"].as_u64())
            .collect();
        ids.sort_unstable();
        assert_eq!(ids, (0..100).map(Some).collect::<Vec<_>>());
    }

    #[cfg(unix)]
    #[test]
    fn the_log_is_private_and_never_a_link() {
        use std::os::unix::fs::{PermissionsExt, symlink};
        let state = tempfile::tempdir().unwrap();
        let log = AuditLog {
            state: state.path(),
            rules: Rules::default(),
        };
        let path = state.path().join(NAME);
        std::fs::write(&path, "").unwrap();
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
        log.record(&json!({"event": "fixture"})).unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
        std::fs::remove_file(&path).unwrap();
        let other = state.path().join("other");
        std::fs::write(&other, "").unwrap();
        symlink(&other, &path).unwrap();
        assert!(log.record(&json!({"event": "fixture"})).is_err());
        assert!(log.ready().is_err());
        assert_eq!(std::fs::read_to_string(other).unwrap(), "");
    }

    #[test]
    fn the_lock_ends_before_an_inherited_descriptor_closes() {
        let state = tempfile::tempdir().unwrap();
        let dir = Dir::open(state.path(), false).unwrap();
        let log = open(&dir).unwrap();
        // A program started meanwhile can keep the open file until it runs.
        let inherited = log.0.try_clone().unwrap();
        drop(log);
        drop(open(&dir).unwrap());
        drop(inherited);
    }
}
