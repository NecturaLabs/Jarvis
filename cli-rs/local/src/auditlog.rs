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
    fs::File,
    io::{self, BufRead, BufReader, Read, Seek, SeekFrom, Write},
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
/// The room made for the record of an action before it runs.
const ROOM: u64 = 64 << 10;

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
    /// Open the log before an action, which must not run when it could not be recorded, and make
    /// room for the record.
    pub fn ready(&self) -> io::Result<()> {
        let dir = Dir::open(self.state, true)?;
        self.room(&dir, ROOM, LOG_BYTES, Timestamp::now()).map(drop)
    }

    /// Write one event.
    pub fn record(&self, event: &Value) -> io::Result<()> {
        self.write(event, Timestamp::now(), LOG_BYTES).map(drop)
    }

    /// Write what became of an action, and wait until it is on the disk. The other writers need not
    /// wait for a slow disk as well.
    pub fn record_action(&self, receipt: &Value) -> io::Result<()> {
        settled(
            self.write(receipt, Timestamp::now(), LOG_BYTES)?,
            File::sync_data,
        )
    }

    fn write(&self, event: &Value, now: Timestamp, most: u64) -> io::Result<Lease> {
        let line = line(entry(event, now, self.rules.digest))?;
        let dir = Dir::open(self.state, true)?;
        let mut log = self.room(&dir, line.len() as u64, most, now)?;
        log.0.write_all(&line)?;
        Ok(log)
    }

    /// The log, locked, with room for `bytes` more. One that is full and cannot be moved is written
    /// on: an event in a log that is too large is better than none.
    fn room(&self, dir: &Dir, bytes: u64, most: u64, now: Timestamp) -> io::Result<Lease> {
        let until = Instant::now() + WAIT;
        let mut log = open(dir, until)?;
        // Another writer may have filled the new log before this one has its lock.
        loop {
            let size = inspect(&log.0)?.size;
            if size == 0 || size + bytes <= most || rotate(dir).is_err() {
                return Ok(log);
            }
            log = open(dir, until)?;
            self.expire_older(dir, now);
        }
    }

    /// The newest event that has every field of `wanted`, such as `{"event": "update"}`, also from
    /// the older logs. A log or a line that cannot be read holds none.
    pub fn last(&self, wanted: &Map<String, Value>) -> Option<Value> {
        let mut held = self.hold().ok()??;
        let names = held.names.clone();
        names.iter().find_map(|name| {
            let mut data = Vec::new();
            held.copy(name, &mut data).ok()?;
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
        if self.rules.keep_days == 0 {
            return Ok(());
        }
        let Some(mut held) = self.hold()? else {
            return Ok(());
        };
        let first = first_written(&held.head()?);
        if first.is_some_and(|first| first < self.cutoff(now)) && rotate(&held.dir).is_ok() {
            // The older logs are the holder's of the log there is now.
            held.log = open(&held.dir, Instant::now() + WAIT)?;
        }
        self.expire_older(&held.dir, now);
        if inspect(&held.log.0)?.size == 0 {
            let _ = held.dir.remove(NAME); // it was made for its lock
        }
        Ok(())
    }

    /// Every file of the log, with no writer at work until this is dropped. None without a log.
    pub fn hold(&self) -> io::Result<Option<Held>> {
        if !self.state.is_dir() {
            return Ok(None);
        }
        let dir = Dir::open(self.state, false)?;
        let there = |dir: &Dir| -> Vec<String> {
            files().filter(|name| dir.metadata(name).is_ok()).collect()
        };
        let before = there(&dir);
        if before.is_empty() {
            return Ok(None);
        }
        let log = open(&dir, Instant::now() + WAIT)?;
        let mut names = there(&dir);
        if !before.iter().any(|name| name == NAME) {
            names.retain(|name| name != NAME); // made just now, for its lock
        }
        Ok(Some(Held { dir, log, names }))
    }

    fn cutoff(&self, now: Timestamp) -> Timestamp {
        let days = SignedDuration::from_hours(24 * i64::from(self.rules.keep_days));
        now.checked_sub(days).unwrap_or(Timestamp::MIN)
    }

    /// Take the old events out of the older logs. One that cannot be changed is left. The caller
    /// holds the lock of the log.
    fn expire_older(&self, dir: &Dir, now: Timestamp) {
        if self.rules.keep_days == 0 {
            return;
        }
        let cutoff = self.cutoff(now);
        for name in files().skip(1) {
            let Ok(head) = dir.head(&name, HEAD_BYTES) else {
                continue;
            };
            if first_written(&head).is_some_and(|first| first < cutoff) {
                let _ = keep_since(dir, &name, cutoff);
            }
        }
    }
}

/// Lets the next writer have the log, and only then waits until it is `on_disk`.
fn settled(log: Lease, on_disk: impl FnOnce(&File) -> io::Result<()>) -> io::Result<()> {
    log.0.unlock()?;
    on_disk(&log.0)
}

/// All files of the log, held against writers.
pub struct Held {
    dir: Dir,
    log: Lease,
    /// The files there are, the newest first.
    pub names: Vec<String>,
}

impl Held {
    /// Write what one of the files holds to `out`. The log itself is read through the handle that
    /// has its lock: Windows lets no other handle read it.
    pub fn copy(&mut self, name: &str, out: &mut impl Write) -> io::Result<()> {
        if name == NAME {
            self.log.0.seek(SeekFrom::Start(0))?;
            io::copy(&mut self.log.0, out)?;
        } else {
            io::copy(&mut self.dir.regular(name)?, out)?;
        }
        Ok(())
    }

    /// Delete every file and return their names. Who waits for the log finds it gone and begins a
    /// new one.
    pub fn delete(self) -> io::Result<Vec<String>> {
        for name in files() {
            absent(self.dir.remove(&name))?;
        }
        Ok(self.names)
    }

    fn head(&mut self) -> io::Result<Vec<u8>> {
        let mut data = Vec::new();
        self.log.0.seek(SeekFrom::Start(0))?;
        (&self.log.0)
            .take(HEAD_BYTES as u64)
            .read_to_end(&mut data)?;
        Ok(data)
    }
}

/// Every file the log can have: itself, then the older ones, the newest first. The last is there
/// only while the log is moved, or when that was cut short.
pub fn files() -> impl Iterator<Item = String> {
    std::iter::once(NAME.to_owned()).chain((1..=OLDER_LOGS + 1).map(older))
}

fn older(number: usize) -> String {
    format!("{NAME}.{number}")
}

/// The log, private and locked. When another writer moved it aside meanwhile, the new one.
fn open(dir: &Dir, until: Instant) -> io::Result<Lease> {
    const PAUSE: Duration = Duration::from_millis(5);
    loop {
        let locked = dir.lock_until(NAME, until).and_then(|file| {
            let log = Lease(file);
            let info = inspect(&log.0)?;
            if !info.single {
                return Err(invalid());
            }
            let there = absent(dir.metadata(NAME))?;
            Ok(there.is_some_and(|now| now.id == info.id).then_some(log))
        });
        let is_over = Instant::now() >= until;
        match locked {
            Ok(Some(log)) => return Ok(log),
            Ok(None) => {}
            // It was moved between the look for it and its opening.
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            // Windows opens no file that was deleted while somebody still has it open.
            Err(error)
                if cfg!(windows) && error.kind() == io::ErrorKind::PermissionDenied && !is_over =>
            {
                std::thread::sleep(PAUSE);
            }
            Err(error) => return Err(error),
        }
        if is_over {
            return Err(io::ErrorKind::WouldBlock.into());
        }
    }
}

/// Move each older log one place on, then the log itself, and drop the oldest. When one of them
/// cannot be moved, all are put back.
fn rotate(dir: &Dir) -> io::Result<()> {
    rotate_by(&|from, to| dir.rename(from, to))?;
    let _ = dir.remove(&older(OLDER_LOGS + 1));
    Ok(())
}

fn rotate_by(rename: &dyn Fn(&str, &str) -> io::Result<()>) -> io::Result<()> {
    let mut free = OLDER_LOGS + 1; // the place that the last move left empty
    let moved = (1..=OLDER_LOGS).rev().try_for_each(|number| {
        absent(rename(&older(number), &older(number + 1)))?;
        free = number;
        Ok(())
    });
    moved
        .and_then(|()| rename(NAME, &older(1)))
        .inspect_err(|_| {
            for number in free..=OLDER_LOGS {
                let _ = rename(&older(number + 1), &older(number));
            }
        })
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

/// Leave in an older log the events from `cutoff` on, and those whose time cannot be read. It goes
/// line by line: older clients let their log grow without end.
fn keep_since(dir: &Dir, name: &str, cutoff: Timestamp) -> io::Result<()> {
    let mut log = BufReader::new(dir.regular(name)?);
    let mut left = false;
    let kept = dir.stage_by(|out| {
        let mut line = Vec::new();
        while log.read_until(b'\n', &mut line)? > 0 {
            if written_at(&line).is_none_or(|when| when >= cutoff) {
                out.write_all(&line)?;
                left = true;
            }
            line.clear();
        }
        Ok(())
    })?;
    drop(log);
    if left {
        kept.publish(name, true)?;
        dir.sync()
    } else {
        dir.remove(name)
    }
}

#[cfg(test)]
mod tests;
