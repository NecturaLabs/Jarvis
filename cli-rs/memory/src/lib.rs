//! Long-term memory: the facts the user asked Jarvis to keep, found again by their words (ADR 0040,
//! ADR 0084).
//!
//! One private SQLite file, opened for each call and closed again, so nothing of a memory stays in the
//! program after its answer. No error names a memory's words. `contracts/memory.json` holds the rules,
//! and `contracts/cases/memory.json` holds this crate and `jarvis/longterm/store.py` to the same
//! answers.
#![forbid(unsafe_code)]

mod file;
mod rank;
pub mod rules;

use file::Use;
pub use file::{Stopped, WAIT, backup};
use jarvis_contracts::words::hex;
use jiff::{Timestamp, civil::Date, tz::TimeZone};
use rank::{Ask, RANKING};
use rusqlite::{Connection, OptionalExtension, Row, params};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::HashSet,
    fmt,
    path::{Path, PathBuf},
    time::Duration,
};

pub const SEARCH_HITS: usize = RANKING.at("search_hits").whole();
const RECALL_ITEMS: usize = RANKING.at("recall_items").whole();
const RECALL_CHARACTERS: usize = RANKING.at("recall_characters").whole();
const RECALL_READ: usize = RANKING.at("recall_read").whole();
const RECALL_WORDS: usize = RANKING.at("recall_words").whole();
const RECALL_CANDIDATES: usize = RANKING.at("recall_candidates").whole();
const RECALL_SHARE: f64 = RANKING.at("recall_share").number();
const RECALL_COVER: f64 = RANKING.at("recall_cover").number();
const CLOSE_CANDIDATES: usize = RANKING.at("close_candidates").whole();
const CLOSE_SHARE: f64 = RANKING.at("close_share").number();
const STRENGTH_DECAY: f64 = RANKING.at("strength_decay").number();
const DAY_S: f64 = 86_400.0;
const SELECT: &str =
    "SELECT id, text, topics, saved, changed, outside, recalled, revision FROM memories";

/// Why a call did nothing. None of them says a word of a memory.
#[derive(Debug)]
pub enum Error {
    /// The file cannot be used: not private, damaged, busy or written by a newer Jarvis.
    File(String),
    /// The text cannot be a memory.
    Text(String),
    /// It looks like it holds a secret, which is never stored.
    Secret(&'static str),
    /// The store holds as many memories as it keeps.
    Full,
    /// There is no such memory.
    Missing(i64),
    /// The memory is not the one the caller read.
    Changed(i64),
    /// Nobody waits for the call any more, so it changed nothing.
    Stopped,
}

impl fmt::Display for Error {
    fn fmt(&self, out: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::File(why) | Self::Text(why) => out.write_str(why),
            Self::Secret(why) => out.write_str(why),
            Self::Full => out.write_str("long-term memory is full"),
            Self::Missing(id) => write!(out, "there is no memory {id}"),
            Self::Changed(id) => write!(out, "memory {id} was changed since"),
            Self::Stopped => out.write_str("nobody waits for it any more"),
        }
    }
}

impl std::error::Error for Error {}

impl From<rusqlite::Error> for Error {
    /// SQLite's own words for the code: its longer message can repeat a part of what was asked.
    fn from(error: rusqlite::Error) -> Self {
        if error.sqlite_error_code() == Some(rusqlite::ErrorCode::OperationInterrupted) {
            return Self::Stopped;
        }
        let said = error.sqlite_error().map(ToString::to_string);
        let why = match &said {
            // "Error code 5: database is locked": the number says nothing to a user.
            Some(said) => said.split_once(": ").map_or(&**said, |(_, why)| why),
            None => "it holds something else than memories",
        };
        Self::File(format!("the memory file could not be used ({why})"))
    }
}

/// One memory as kept.
#[derive(Clone, Debug, PartialEq)]
pub struct Memory {
    pub id: i64,
    pub text: String,
    pub topics: Vec<String>,
    pub saved: f64,
    pub changed: f64,
    /// Outside text was in the request that saved it, which the user then allowed.
    pub outside: bool,
    /// The days it was used, `YYYY-MM-DD` in UTC, the oldest first.
    pub recalled: Vec<String>,
    /// Counts its corrections.
    pub revision: i64,
}

fn time(seconds: f64) -> Timestamp {
    Timestamp::from_microsecond((seconds * 1e6).round() as i64).unwrap_or(Timestamp::UNIX_EPOCH)
}

fn day(seconds: f64) -> String {
    time(seconds).strftime("%Y-%m-%d").to_string()
}

fn midnight(day: &str) -> Option<f64> {
    let day = Date::strptime("%Y-%m-%d", day).ok()?;
    let start = day.to_zoned_datetime(TimeZone::UTC).ok()?;
    Some(start.timestamp().as_second() as f64)
}

impl Memory {
    fn read(row: &Row<'_>) -> rusqlite::Result<Self> {
        let topics: String = row.get(2)?;
        let recalled: String = row.get(6)?;
        Ok(Self {
            id: row.get(0)?,
            text: row.get(1)?,
            topics: if topics.is_empty() {
                Vec::new()
            } else {
                topics.split('\n').map(str::to_owned).collect()
            },
            saved: row.get(3)?,
            changed: row.get(4)?,
            outside: row.get(5)?,
            recalled: recalled.split_whitespace().map(str::to_owned).collect(),
            revision: row.get(7)?,
        })
    }

    /// When it was last saved, corrected or recalled, in seconds since 1970.
    pub fn used(&self) -> f64 {
        let last = self.recalled.last().and_then(|day| midnight(day));
        last.map_or(self.changed, |last| last.max(self.changed))
    }

    /// The memory as programs read it, with its times in UTC.
    pub fn entry(&self) -> Value {
        let when = |seconds| {
            time(seconds)
                .strftime("%Y-%m-%dT%H:%M:%S+00:00")
                .to_string()
        };
        json!({"id": self.id, "text": self.text, "topics": self.topics, "saved": when(self.saved),
            "changed": when(self.changed), "used": when(self.used()), "outside": self.outside})
    }

    /// What tells this memory from any other: a digest of all of it but the days it was used. It is
    /// the one that Python gives, so a change can be held to a memory that Python showed.
    pub fn stamp(&self) -> String {
        let text = |text: &str| {
            let mut out = String::from("\"");
            for unit in Value::from(text).to_string()[1..].encode_utf16() {
                match char::from_u32(unit.into()).filter(char::is_ascii) {
                    Some('\u{7f}') | None => out.push_str(&format!("\\u{unit:04x}")),
                    Some(plain) => out.push(plain),
                }
            }
            out
        };
        let topics: Vec<_> = self.topics.iter().map(|topic| text(topic)).collect();
        let whole = format!(
            "[{}, {}, {}, [{}], {}, {}, {}]",
            self.id,
            self.revision,
            text(&self.text),
            topics.join(", "),
            // As Python writes them: `format!` ends a number that lies between two in another digit.
            Value::from(self.saved),
            Value::from(self.changed),
            self.outside
        );
        hex(&Sha256::digest(whole))
    }

    /// How lately and how often it was saved, corrected or recalled: the power law of forgetting.
    fn strength(&self, now: f64) -> f64 {
        let days = self.recalled.iter().filter_map(|day| midnight(day));
        std::iter::once(self.changed)
            .chain(days)
            .map(|when| ((now - when) / DAY_S).max(1.0).powf(-STRENGTH_DECAY))
            .sum()
    }
}

/// What the caller read of a memory, to which a change of it is held.
#[derive(Clone, Copy, Debug, Default)]
pub struct Read<'a> {
    pub revision: Option<i64>,
    pub stamp: Option<&'a str>,
}

/// A memory to keep.
#[derive(Clone, Copy, Debug, Default)]
pub struct New<'a> {
    pub text: &'a str,
    /// Words to find it by. A correction given none keeps the old ones.
    pub topics: Option<&'a [String]>,
    /// Outside text was in the request.
    pub outside: bool,
    /// The memory it takes the place of, as the caller read it.
    pub replaces: Option<(i64, Read<'a>)>,
    /// It is wanted beside a memory that it is close to.
    pub separate: bool,
}

/// What became of a memory to keep.
#[derive(Clone, Debug, PartialEq)]
pub enum Saved {
    New(Memory),
    Replaced(Memory),
    /// It was kept already.
    Known(Memory),
    /// Nothing was kept: these are close to it, the closest first.
    Similar(Vec<Memory>),
}

/// The memories in one private file.
#[derive(Clone)]
pub struct Store<'a> {
    /// Looked up once, so that all one store does is done in one folder.
    path: PathBuf,
    /// The language of replies, whose grammar words do not count. Empty for English.
    pub language: &'a str,
    /// The time to go by in place of the clock's.
    pub now: Option<f64>,
    /// How long a call waits for another program that has the file.
    pub wait: Duration,
    /// Says that nobody waits for a call any more. It then ends soon, and makes no change.
    pub stop: Option<Stopped>,
}

type Done<T> = Result<T, Error>;

fn by_ids(db: &Connection, ids: impl IntoIterator<Item = i64>) -> Done<Vec<Memory>> {
    let mut one = db.prepare_cached(&format!("{SELECT} WHERE id = ?1"))?;
    let found = ids
        .into_iter()
        .filter_map(|id| one.query_row([id], Memory::read).optional().transpose());
    Ok(found.collect::<Result<_, _>>()?)
}

fn count(db: &Connection) -> Done<i64> {
    Ok(db.query_row("SELECT count(*) FROM memories", [], |row| row.get(0))?)
}

/// Memory `id`, which must be there and the one the caller read.
fn held(db: &Connection, id: i64, read: Read<'_>) -> Done<Memory> {
    let found = by_ids(db, [id])?.pop().ok_or(Error::Missing(id))?;
    let other = read
        .revision
        .is_some_and(|revision| revision != found.revision)
        || read.stamp.is_some_and(|stamp| stamp != found.stamp());
    if other {
        return Err(Error::Changed(id));
    }
    Ok(found)
}

impl Store<'_> {
    pub fn new(path: &Path) -> Self {
        Self {
            path: file::real(path),
            language: "",
            now: None,
            wait: WAIT,
            stop: None,
        }
    }

    fn open<T>(&self, what: Use, work: impl FnOnce(&Connection) -> Done<T>) -> Done<Option<T>> {
        let done = file::open(&self.path, what, self.wait, self.stop.as_ref(), work);
        match done {
            // Nothing was changed, whatever the reason was: the file may have been busy all the time.
            Err(_) if self.stop.as_ref().is_some_and(|stop| stop()) => Err(Error::Stopped),
            done => done,
        }
    }

    fn time(&self) -> f64 {
        self.now
            .unwrap_or_else(|| Timestamp::now().as_microsecond() as f64 / 1e6)
    }

    fn read<T>(&self, work: impl FnOnce(&Connection) -> Done<T>) -> Done<Option<T>> {
        self.open(Use::Read, work)
    }

    /// Delete the copy made before the first change: words that are gone here must not stay there.
    /// Each change that takes words out tries it before it is there for good, since this program may
    /// end right after. The error is for the user, who must hear it before that the change is done.
    pub fn drop_backup(&self) -> Result<(), String> {
        file::drop_backup(&self.path).map_err(|left| {
            let copy = backup(&self.path);
            let name = copy.file_name().unwrap_or_default().to_string_lossy();
            let said = match left {
                file::Left::Foreign => "foreign",
                file::Left::Failed(_) => "copy",
            };
            file::FILE.at(said).words().replace("{name}", &name)
        })
    }

    /// How many memories are kept.
    pub fn count(&self) -> Done<i64> {
        Ok(self.read(count)?.unwrap_or(0))
    }

    /// Memory `id`, none when there is no such one.
    pub fn get(&self, id: i64) -> Done<Option<Memory>> {
        Ok(self
            .read(|db| by_ids(db, [id]))?
            .and_then(|mut found| found.pop()))
    }

    /// The memories changed most lately, the newest first, `limit` of them from `offset`.
    pub fn newest(&self, limit: usize, offset: usize) -> Done<Vec<Memory>> {
        let found = self.read(|db| {
            let order = "ORDER BY changed DESC, id DESC LIMIT ?1 OFFSET ?2";
            let mut rows = db.prepare(&format!("{SELECT} {order}"))?;
            let rows = rows.query_map(params![limit as i64, offset as i64], Memory::read)?;
            Ok(rows.collect::<Result<_, _>>()?)
        })?;
        Ok(found.unwrap_or_default())
    }

    /// The memories that share a word with `query`, best first; the newest for no words. It reaches
    /// the `SEARCH_DEPTH` that the index ranks highest, however many more share a word.
    pub fn search(&self, query: &str, limit: usize, offset: usize) -> Done<Vec<Memory>> {
        if query.trim().is_empty() {
            return self.newest(limit, offset);
        }
        let found = self.read(|db| {
            let words = rank::content_words(db, query, self.language)?;
            let words = rank::words(db, &words, false)?;
            let count = count(db)?;
            let weights: Vec<_> = words
                .iter()
                .map(|w| rank::weight(count, w.holders))
                .collect();
            let ranked = rank::rank(
                db,
                &Ask {
                    words: &words,
                    weights: &weights,
                    depth: rules::SEARCH_DEPTH,
                    text_only: false,
                    viable: &|_, _| true,
                },
            )?;
            let mut found = by_ids(db, ranked.keys().copied())?;
            found.sort_by(|a, b| {
                (ranked[&b.id].0.total_cmp(&ranked[&a.id].0))
                    .then(b.changed.total_cmp(&a.changed))
                    .then(b.id.cmp(&a.id))
            });
            Ok(found)
        })?;
        Ok(found
            .unwrap_or_default()
            .into_iter()
            .skip(offset)
            .take(limit)
            .collect())
    }

    /// The few memories that clearly bear on `words`, and a note that they were used today. None when
    /// no memory shares enough with them. Without `outside`, those saved beside outside text are
    /// neither given nor noted.
    pub fn recall(&self, words: &str, outside: bool) -> Done<Vec<Memory>> {
        let words: String = words.chars().take(RECALL_READ).collect();
        if words.trim().is_empty() {
            return Ok(Vec::new());
        }
        let now = self.time();
        let given = self.read(|db| {
            let mut said = rank::content_words(db, &words, self.language)?;
            let covers = RECALL_COVER * said.len() as f64;
            said.sort_by_cached_key(|word| (std::cmp::Reverse(word.chars().count()), word.clone()));
            said.truncate(RECALL_WORDS);
            let asked = rank::words(db, &said, false)?;
            let count = count(db)?;
            let weights: Vec<_> = asked
                .iter()
                .map(|w| rank::weight(count, w.holders))
                .collect();
            let least = RECALL_SHARE * rank::weight(count, 1);
            let bears = |weight: f64, shared: f64| weight >= least && shared >= covers;
            let mut ranked = rank::rank(
                db,
                &Ask {
                    words: &asked,
                    weights: &weights,
                    depth: RECALL_CANDIDATES,
                    text_only: false,
                    viable: &bears,
                },
            )?;
            ranked.retain(|_, (weight, shared)| bears(*weight, *shared));
            let mut found = by_ids(db, ranked.keys().copied())?;
            found.retain(|memory| outside || !memory.outside);
            found.sort_by(|a, b| {
                (ranked[&b.id].0.total_cmp(&ranked[&a.id].0))
                    .then(b.strength(now).total_cmp(&a.strength(now)))
                    .then(b.id.cmp(&a.id))
            });
            let mut room = RECALL_CHARACTERS;
            Ok(found
                .into_iter()
                .take(RECALL_ITEMS)
                .map_while(|memory| {
                    room = room.checked_sub(memory.text.chars().count())?;
                    Some(memory)
                })
                .collect::<Vec<_>>())
        })?;
        let given = given.unwrap_or_default();
        let today = day(now);
        if given.iter().any(|memory| !memory.recalled.contains(&today)) {
            #[cfg(test)]
            tests::reached("found");
            // The request does not wait for another program just to note a day. When the file is busy,
            // what was found still stands.
            let at_once = Self {
                wait: Duration::ZERO,
                ..self.clone()
            };
            let _ = at_once.open(Use::Add, |db| {
                for memory in &given {
                    // One corrected or forgotten since has not the words that the request recalled.
                    if held(
                        db,
                        memory.id,
                        Read {
                            revision: None,
                            stamp: Some(&memory.stamp()),
                        },
                    )
                    .is_ok()
                    {
                        note(db, memory, &today)?;
                    }
                }
                Ok(())
            });
        }
        Ok(given)
    }

    /// The memories neither saved, corrected nor recalled for `days`, the longest unused first.
    pub fn unused(&self, days: u64) -> Done<Vec<Memory>> {
        let before = self.time() - days as f64 * DAY_S;
        let found = self.read(|db| {
            let mut rows = db.prepare(&format!("{SELECT} WHERE changed < ?1"))?;
            let rows = rows.query_map([before], Memory::read)?;
            Ok(rows.collect::<Result<Vec<_>, _>>()?)
        })?;
        let mut stale = found.unwrap_or_default();
        stale.retain(|memory| memory.used() < before);
        stale.sort_by(|a, b| a.used().total_cmp(&b.used()).then(a.id.cmp(&b.id)));
        Ok(stale)
    }

    /// Keep a memory, or put it in place of another. One kept already is not kept twice, and one that
    /// is close to a kept one is not added unless both are wanted.
    ///
    /// A correction keeps the mark of outside text unless nothing of the old memory stays: other
    /// words, and none of its topics.
    pub fn save(&self, new: New<'_>) -> Done<Saved> {
        let text = rules::line(new.text).map_err(Error::Text)?;
        let given = new.topics.unwrap_or_default().iter().map(String::as_str);
        let topics = rules::topics(given).map_err(Error::Text)?;
        if let Some(why) = std::iter::once(&text)
            .chain(&topics)
            .find_map(|part| rules::secret(part))
        {
            return Err(Error::Secret(why));
        }
        let (now, same) = (self.time(), rules::same(&text));
        let what = if new.replaces.is_some() {
            Use::Remove
        } else {
            Use::Add
        };
        let saved = self.open(what, |db| {
            let old = new
                .replaces
                .map(|(id, read)| held(db, id, read))
                .transpose()?;
            let known = db
                .query_row(
                    &format!("{SELECT} WHERE same = ?1 AND id != ?2"),
                    params![same, old.as_ref().map_or(0, |old| old.id)],
                    Memory::read,
                )
                .optional()?;
            let kept = |id| by_ids(db, [id])?.pop().ok_or(Error::Missing(id));
            if let Some(known) = known {
                note(db, &known, &day(now))?;
                return Ok(Saved::Known(kept(known.id)?));
            }
            if let Some(old) = old {
                let topics = if new.topics.is_some() {
                    &topics
                } else {
                    &old.topics
                };
                let were: HashSet<_> = old.topics.iter().map(|topic| rules::same(topic)).collect();
                let stays = same == rules::same(&old.text)
                    || topics
                        .iter()
                        .any(|topic| were.contains(&rules::same(topic)));
                db.execute(
                    "UPDATE memories SET text = ?1, topics = ?2, same = ?3, changed = ?4, outside = ?5,
                     revision = revision + 1 WHERE id = ?6",
                    params![
                        text,
                        topics.join("\n"),
                        same,
                        now,
                        new.outside || (old.outside && stays),
                        old.id
                    ],
                )?;
                let _ = self.drop_backup();
                return Ok(Saved::Replaced(kept(old.id)?));
            }
            if !new.separate {
                let close = self.close(db, &text)?;
                if !close.is_empty() {
                    return Ok(Saved::Similar(close));
                }
            }
            if count(db)? >= rules::KEPT as i64 {
                return Err(Error::Full);
            }
            db.execute(
                "INSERT INTO memories(text, topics, same, saved, changed, outside)
                 VALUES (?1, ?2, ?3, ?4, ?4, ?5)",
                params![text, topics.join("\n"), same, now, new.outside],
            )?;
            Ok(Saved::New(kept(db.last_insert_rowid())?))
        })?;
        // No file is made to change what is not there.
        saved.ok_or(Error::Missing(new.replaces.map_or(0, |(id, _)| id)))
    }

    /// The kept memories that `text` is close to, the closest first: the weight of the words two
    /// memories share over the weight of all the words of both, as if `text` were kept too.
    fn close(&self, db: &Connection, text: &str) -> Done<Vec<Memory>> {
        let words = rank::content_words(db, text, self.language)?;
        let count = count(db)? + 1;
        let held = rank::words(db, &words, true)?;
        let weigh = |word: &String| {
            let holders = held.iter().find(|held| held.word == *word);
            rank::weight(count, holders.map_or(0, |held| held.holders) + 1)
        };
        let whole: f64 = words.iter().map(weigh).sum();
        if words.is_empty() {
            return Ok(Vec::new());
        }
        let weights: Vec<_> = held.iter().map(|held| weigh(&held.word)).collect();
        let shared = rank::rank(
            db,
            &Ask {
                words: &held,
                weights: &weights,
                depth: CLOSE_CANDIDATES,
                text_only: true,
                viable: &|weight, _| weight / whole >= CLOSE_SHARE,
            },
        )?;
        // All of both weighs at least all of `text`, so only these can be close enough.
        let mut likely: Vec<_> = (shared.iter().map(|(&id, &(weight, _))| (weight, id)))
            .filter(|(weight, _)| weight / whole >= CLOSE_SHARE)
            .collect();
        likely.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(&b.1)));
        let likely = &likely[likely.len().saturating_sub(SEARCH_HITS)..];
        let mut close = Vec::new();
        for memory in by_ids(db, likely.iter().map(|&(_, id)| id))? {
            let mut own = rank::content_words(db, &memory.text, self.language)?;
            own.retain(|word| {
                !words
                    .iter()
                    .any(|other| word == other || rank::near(word, other))
            });
            let others = rank::words(db, &own, true)?;
            let rest: f64 = own
                .iter()
                .map(|word| {
                    let holders = others.iter().find(|other| other.word == *word);
                    rank::weight(count, holders.map_or(0, |other| other.holders))
                })
                .sum();
            let share = shared[&memory.id].0 / (whole + rest);
            if share >= CLOSE_SHARE {
                close.push((share, memory));
            }
        }
        close.sort_by(|a, b| {
            b.0.total_cmp(&a.0)
                .then(b.1.changed.total_cmp(&a.1.changed))
        });
        close.truncate(RECALL_ITEMS);
        Ok(close.into_iter().map(|(_, memory)| memory).collect())
    }

    /// Delete a memory and give it as it was. Whoever says that it is gone asks `drop_backup` first.
    pub fn forget(&self, id: i64, read: Read<'_>) -> Done<Memory> {
        let gone = self.open(Use::Remove, |db| {
            let gone = held(db, id, read)?;
            db.execute("DELETE FROM memories WHERE id = ?1", [id])?;
            let _ = self.drop_backup();
            Ok(gone)
        })?;
        gone.ok_or(Error::Missing(id))
    }

    /// Delete every memory and say how many there were.
    pub fn clear(&self) -> Done<i64> {
        let gone = self.open(Use::Remove, |db| {
            let count = count(db)?;
            db.execute("DELETE FROM memories", [])?;
            let _ = self.drop_backup();
            Ok(count)
        })?;
        Ok(gone.unwrap_or(0))
    }
}

/// Note a day as one on which `memory` was used.
fn note(db: &Connection, memory: &Memory, today: &String) -> Done<()> {
    if memory.recalled.contains(today) {
        return Ok(());
    }
    let mut days = memory.recalled.clone();
    days.push(today.clone());
    days.sort();
    days.dedup();
    let days = days[days.len().saturating_sub(rules::DAYS_OF_USE)..].join(" ");
    db.execute(
        "UPDATE memories SET recalled = ?1 WHERE id = ?2",
        params![days, memory.id],
    )?;
    Ok(())
}

#[cfg(test)]
mod tests;
