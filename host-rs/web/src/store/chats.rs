//! The conversations each account keeps, in a file of its own.
//!
//! The statements are those of `webchat/store.py`. A reply is added by the Python server alone.

use std::{
    collections::{BTreeSet, HashMap, HashSet},
    path::{Path, PathBuf},
    sync::{Arc, Mutex, PoisonError},
    time::{Duration, SystemTime},
};

use jarvis_contracts::LIMITS;
use rusqlite::{OptionalExtension as _, Row, Transaction, params, types::ValueRef};
use serde_json::{Map, Value, json};

use super::{Db, hex, inside::Inside, limit, nanos, random};
use crate::shown::Shown;

/// The most chats listed, and the most deleted at once.
pub const MOST_CHATS: usize = LIMITS.at("chat").at("listed").whole();
const LARGEST_IMAGE: i64 = limit("reply_picture", "bytes");
/// How many replies of a chat that is read in parts come with their steps.
const WITH_STEPS: usize = 8;
/// How many accounts keep their file open.
const MOST_OPEN: usize = 32;
const CHECKS: &str = "state/jarvis/checks";
pub const TRANSCRIPTS: &str = "state/jarvis/transcripts";
pub const TRANSCRIPT: &str = "jsonl";
/// A transcript that was compressed while its chat was quiet.
pub const COLD: &str = "jsonl.zst";

/// The files of the accounts, the ones used last kept open.
pub struct Files {
    pub profiles: PathBuf,
    open: Mutex<Vec<(String, Arc<Chats>)>>,
}

impl Files {
    pub fn new(profiles: PathBuf) -> Self {
        Self {
            profiles,
            open: Mutex::default(),
        }
    }

    pub fn of(&self, profile: &str) -> Arc<Chats> {
        let mut open = self.open.lock().unwrap_or_else(PoisonError::into_inner);
        let chats = match open.iter().position(|(name, _)| name == profile) {
            Some(at) => open.remove(at).1,
            None => Arc::new(Chats::new(self.profiles.join(profile))),
        };
        open.truncate(MOST_OPEN - 1);
        open.insert(0, (profile.to_owned(), Arc::clone(&chats)));
        chats
    }
}

pub struct Chats {
    folder: PathBuf,
    db: Db,
}

/// A chat as it is kept.
pub struct Kept {
    pub title: String,
    pub messages: Vec<Value>,
    /// The thinking effort its requests start at, or "".
    pub effort: String,
    pub context: Option<Value>,
    /// Its transcript, when that is compressed: opening the chat makes it ready for the next request.
    pub cold: Option<String>,
}

/// How a page names a reply of a chat.
pub enum Which {
    OfRequest(String),
    /// Its number, as older pages know it.
    Turn(u32),
}

impl Chats {
    fn new(folder: PathBuf) -> Self {
        Self {
            db: Db::of_profile(folder.join("chat.sqlite3"), Duration::from_secs(5)),
            folder,
        }
    }

    /// The chats used last, each with whether its first title is still being found.
    pub fn recent(&self) -> anyhow::Result<Vec<(String, Value)>> {
        self.db.read(|db| {
            db.prepare_cached(
                "SELECT c.id, c.title, j.until > ? FROM chat c \
                 LEFT JOIN chat_title_job j ON j.chat = c.id \
                 ORDER BY c.updated DESC LIMIT ?",
            )?
            .query_map(params![nanos(), limit("chat", "listed")], |row| {
                let (id, title): (String, String) = (row.get(0)?, row.get(1)?);
                let mut shown = json!({"id": id, "title": title});
                if row.get::<_, Option<bool>>(2)? == Some(true) {
                    shown["title_pending"] = true.into();
                }
                Ok((id, shown))
            })?
            .collect()
        })
    }

    /// Sets a title without making the chat the latest, and ends the search for one.
    pub fn rename(&self, key: &str, title: &str) -> anyhow::Result<bool> {
        self.db.change(|db| {
            let found = db.execute("UPDATE chat SET title = ? WHERE id = ?", [title, key])?;
            db.execute("DELETE FROM chat_title_job WHERE chat = ?", [key])?;
            Ok(found > 0)
        })
    }

    pub fn set_effort(&self, key: &str, effort: &str) -> anyhow::Result<bool> {
        self.db.change(|db| {
            // Selected, not given: only a chat that is kept has one.
            let kept = db.execute(
                "INSERT INTO chat_effort SELECT id, ? FROM chat WHERE id = ? \
                 ON CONFLICT(chat) DO UPDATE SET effort = excluded.effort",
                [effort, key],
            )?;
            Ok(kept > 0)
        })
    }

    /// The steps of one reply, which a chat read in parts leaves out.
    pub fn activity(&self, key: &str, request: &str, shown: &Shown) -> anyhow::Result<Vec<Value>> {
        let kept: Option<String> = self.db.read(|db| {
            db.prepare_cached(
                "SELECT a.snapshot FROM turn_activity a JOIN turn t ON t.seq=a.turn \
                 LEFT JOIN turn_link l ON l.turn=t.seq \
                 WHERE t.chat=? AND COALESCE(l.request,'legacy-'||t.seq)=?",
            )?
            .query_row([key, request], |row| row.get(0))
            .optional()
        })?;
        kept.map_or_else(|| Ok(Vec::new()), |kept| shown.steps(&kept))
    }

    /// A picture in a reply, with its type.
    pub fn image(&self, key: &str) -> anyhow::Result<Option<(String, Vec<u8>)>> {
        self.db.read(|db| {
            db.prepare_cached(
                "SELECT mime, data FROM reply_image \
                 WHERE id = ? AND typeof(data) = 'blob' AND length(data) BETWEEN 1 AND ?",
            )?
            .query_row(params![key, LARGEST_IMAGE], |row| {
                Ok((row.get(0)?, row.get(1)?))
            })
            .optional()
        })
    }

    /// A chat with all that the page shows of it. When it is `paged`, only the latest replies come
    /// with their steps.
    pub fn get(&self, key: &str, paged: bool, shown: &Shown) -> anyhow::Result<Option<Kept>> {
        let read = self.db.read(|db| {
            let title = db
                .prepare_cached("SELECT title FROM chat WHERE id = ?")?
                .query_row([key], |row| row.get(0))
                .optional()?;
            title
                .map(|title| Rows::read(db, key, title, paged))
                .transpose()
        })?;
        let Some(rows) = read else {
            return Ok(None);
        };
        // One from before chats had a transcript gets its name from the Python server.
        let session = rows.session.as_deref();
        let session = session.ok_or_else(|| anyhow::anyhow!("a chat without a transcript"))?;
        let is_cold = Inside::open(&self.folder, TRANSCRIPTS).is_ok_and(|transcripts| {
            !transcripts.has(&format!("{session}.{TRANSCRIPT}"))
                && transcripts.has_file(&format!("{session}.{COLD}"))
        });
        let cold = is_cold.then(|| session.to_owned());
        Ok(Some(Kept {
            messages: rows.messages(shown)?,
            title: rows.title,
            effort: rows.effort,
            context: rows.context,
            cold,
        }))
    }

    /// What a kept chat is called, and the transcript its requests go into. An older chat gets one.
    /// An account that never had a chat has no file yet.
    pub fn begins(&self, key: &str) -> anyhow::Result<Option<(String, String)>> {
        if !self.has_file() {
            return Ok(None);
        }
        let title: Option<String> = self.db.read(|db| {
            db.prepare_cached("SELECT title FROM chat WHERE id = ?")?
                .query_row([key], |row| row.get(0))
                .optional()
        })?;
        let Some(title) = title else {
            return Ok(None);
        };
        let new = new_session()?;
        let session = self.db.change(|db| {
            let kept = "INSERT INTO chat_session VALUES (?, ?) ON CONFLICT(chat) DO NOTHING";
            db.execute(kept, [key, &new])?;
            let session = "SELECT session FROM chat_session WHERE chat = ?";
            db.query_row(session, [key], |row| row.get(0))
        })?;
        Ok(Some((title, session)))
    }

    pub fn has(&self, key: &str) -> anyhow::Result<bool> {
        if !self.has_file() {
            return Ok(false);
        }
        self.db.read(|db| {
            db.prepare_cached("SELECT 1 FROM chat WHERE id = ?")?
                .exists([key])
        })
    }

    fn has_file(&self) -> bool {
        self.folder.join("chat.sqlite3").symlink_metadata().is_ok()
    }

    /// The end of a request whose reply was kept, as its page would have heard it.
    pub fn committed(
        &self,
        key: &str,
        request: &str,
        shown: &Shown,
    ) -> anyhow::Result<Option<Value>> {
        if !self.has_file() {
            return Ok(None);
        }
        let kept = self.db.read(|db| {
            let kept = "SELECT t.reply, s.turn IS NOT NULL, \
                (SELECT COUNT(*) FROM turn WHERE chat = t.chat AND seq < t.seq), \
                c.at, c.reply_s, c.tps \
                FROM turn t JOIN turn_link l ON l.turn = t.seq \
                LEFT JOIN turn_completion c ON c.turn = t.seq \
                LEFT JOIN turn_stopped s ON s.turn = t.seq \
                WHERE t.chat = ? AND l.request = ?";
            let read = |row: &Row<'_>| {
                let event = completed(row.get_ref(3)?, row.get_ref(4)?, row.get_ref(5)?);
                let (reply, is_stopped, turn) = (row.get(0)?, row.get(1)?, row.get(2)?);
                Ok((event, reply, is_stopped, turn))
            };
            let kept = db.query_row(kept, [key, request], read);
            kept.optional()
        })?;
        let Some((mut event, reply, is_stopped, turn)): Option<(_, String, bool, i64)> = kept
        else {
            return Ok(None);
        };
        let kind = if is_stopped { "stopped" } else { "done" };
        event.extend([
            ("text".to_owned(), shown.reply(&reply)?.into()),
            ("turn".to_owned(), turn.into()),
            ("request".to_owned(), request.into()),
            ("recovered".to_owned(), true.into()),
            ("saved".to_owned(), true.into()),
            ("type".to_owned(), kind.into()),
        ]);
        Ok(Some(event.into()))
    }

    /// The text of one saved reply, as it is read aloud, and the transcript of its chat.
    pub fn reply(
        &self,
        key: &str,
        which: &Which,
        shown: &Shown,
    ) -> anyhow::Result<Option<(String, String)>> {
        if !self.has_file() {
            return Ok(None);
        }
        let replies =
            "SELECT t.reply FROM turn t LEFT JOIN turn_link l ON l.turn = t.seq WHERE t.chat = ?1";
        let named = "COALESCE(NULLIF(l.request, ''), 'legacy-' || t.seq) = ?2";
        let reply: Option<String> = self.db.read(|db| {
            match which {
                Which::OfRequest(request) => db
                    .prepare_cached(&format!("{replies} AND {named} ORDER BY t.seq LIMIT 1"))?
                    .query_row(params![key, request], |row| row.get(0)),
                Which::Turn(turn) => db
                    .prepare_cached(&format!("{replies} ORDER BY t.seq LIMIT 1 OFFSET ?2"))?
                    .query_row(params![key, turn], |row| row.get(0)),
            }
            .optional()
        })?;
        let Some(reply) = reply else {
            return Ok(None);
        };
        let begun = self.begins(key)?;
        begun
            .map(|(_, session)| Ok((shown.reply(&reply)?, session)))
            .transpose()
    }

    /// Deletes these chats and returns the ones that were there. What was said stays on the disk,
    /// in a folder Jarvis does not read.
    pub fn delete(&self, keys: &[String]) -> anyhow::Result<Vec<String>> {
        let mut seen = HashSet::new();
        let deleted = self.db.change(|db| {
            let mut deleted: Vec<(String, Option<String>)> = Vec::new();
            for key in keys.iter().filter(|key| seen.insert(*key)) {
                let session = db
                    .query_row(
                        "SELECT session FROM chat_session WHERE chat = ?",
                        [key],
                        |row| row.get(0),
                    )
                    .optional()?;
                if db.execute("DELETE FROM chat WHERE id = ?", [key])? > 0 {
                    deleted.push((key.clone(), session));
                }
            }
            Ok(deleted)
        })?;
        for session in deleted.iter().filter_map(|(_, session)| session.as_deref()) {
            if is_session(session) {
                let _ = set_aside(&self.folder, session);
            }
        }
        Ok(deleted.into_iter().map(|(key, _)| key).collect())
    }
}

/// The name of a new transcript: when it began, in UTC, and six hex digits.
pub fn new_session() -> anyhow::Result<String> {
    let at = jarvis_program::log::stamp(SystemTime::now());
    let digits: String = at.chars().filter(char::is_ascii_digit).take(14).collect();
    let (day, time) = digits.split_at(8);
    Ok(format!("{day}-{time}-{}", hex(&random::<3>()?)))
}

/// Whether `name` is the name of a transcript: a day, a time and six hex digits.
pub fn is_session(name: &str) -> bool {
    let mut parts = name.split('-');
    let mut next = |length: usize, fits: fn(&u8) -> bool| {
        parts
            .next()
            .is_some_and(|part| part.len() == length && part.bytes().all(|byte| fits(&byte)))
    };
    let is_name = next(8, u8::is_ascii_digit)
        && next(6, u8::is_ascii_digit)
        && next(6, |byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'));
    is_name && parts.next().is_none()
}

/// Moves the transcript of a deleted chat to `deleted/`. The chat is gone already, so what cannot
/// be moved stays where it is: nothing lists it any more.
fn set_aside(profile: &Path, session: &str) -> std::io::Result<()> {
    if let Ok(checks) = Inside::open(profile, CHECKS) {
        let _ = checks.remove(format!("{session}.json")); // few chats have one
    }
    let transcripts = Inside::open(profile, TRANSCRIPTS)?;
    let mut name = format!("{session}.{TRANSCRIPT}");
    if !transcripts.has(&name) {
        name = format!("{session}.{COLD}");
    }
    if transcripts.has_file(&name) {
        let aside = transcripts.folder("deleted")?;
        if !aside.has_link(&name) {
            transcripts.give(&name, &aside)?;
        }
    }
    Ok(())
}

struct Turn {
    seq: i64,
    message: String,
    reply: String,
    request: Option<String>,
    /// What is measured of the reply: when it ended, how long it took and how fast it came.
    completed: Map<String, Value>,
}

/// What is kept of a chat, by turn.
struct Rows {
    title: String,
    turns: Vec<Turn>,
    images: HashMap<i64, Vec<Value>>,
    steps: HashMap<i64, String>,
    /// The turns whose steps the page asks for when they are looked at.
    deferred: BTreeSet<i64>,
    todos: HashMap<i64, String>,
    sites: HashMap<i64, String>,
    sent: HashMap<i64, i64>,
    stopped: BTreeSet<i64>,
    session: Option<String>,
    effort: String,
    context: Option<Value>,
}

impl Rows {
    fn read(db: &Transaction<'_>, key: &str, title: String, paged: bool) -> rusqlite::Result<Self> {
        let mut steps: Vec<(i64, String)> = Vec::new();
        let mut deferred = BTreeSet::new();
        if paged {
            let latest = i64::try_from(WITH_STEPS).unwrap_or_default();
            steps.extend(by_turn(
                db,
                "SELECT a.turn, a.snapshot FROM turn_activity a JOIN turn t ON t.seq = a.turn \
                 WHERE t.chat = ?1 ORDER BY a.turn DESC LIMIT ?2",
                params![key, latest],
            )?);
            let mut older = db.prepare_cached(
                "SELECT a.turn FROM turn_activity a JOIN turn t ON t.seq=a.turn \
                 WHERE t.chat=?1 ORDER BY a.turn DESC LIMIT -1 OFFSET ?2",
            )?;
            for turn in older.query_map(params![key, latest], |row| row.get(0))? {
                deferred.insert(turn?);
            }
        } else {
            steps.extend(by_turn(
                db,
                "SELECT a.turn, a.snapshot FROM turn_activity a JOIN turn t ON t.seq = a.turn \
                 WHERE t.chat = ?",
                [key],
            )?);
        }
        let mut images: HashMap<i64, Vec<Value>> = HashMap::new();
        for (turn, image) in by_turn::<Picture>(
            db,
            "SELECT i.turn, i.id, i.caption FROM reply_image i \
             JOIN turn t ON t.seq = i.turn WHERE t.chat = ? ORDER BY i.pos",
            [key],
        )? {
            images.entry(turn).or_default().push(image.0);
        }
        let turns = db
            .prepare_cached(
                "SELECT seq,message,reply,l.request,c.at,c.reply_s,c.tps FROM turn t \
                 LEFT JOIN turn_link l ON t.seq=l.turn \
                 LEFT JOIN turn_completion c ON t.seq=c.turn \
                 WHERE t.chat=? ORDER BY seq",
            )?
            .query_map([key], |row| {
                Ok(Turn {
                    seq: row.get(0)?,
                    message: row.get(1)?,
                    reply: row.get(2)?,
                    request: row.get(3)?,
                    completed: completed(row.get_ref(4)?, row.get_ref(5)?, row.get_ref(6)?),
                })
            })?
            .collect::<Result<_, _>>()?;
        let one = |sql: &str| {
            let mut statement = db.prepare_cached(sql)?;
            statement
                .query_row([key], |row| row.get::<_, String>(0))
                .optional()
        };
        Ok(Self {
            title,
            turns,
            images,
            steps: steps.into_iter().collect(),
            deferred,
            todos: by_turn(
                db,
                "SELECT a.turn, a.snapshot FROM turn_todos a JOIN turn t ON t.seq = a.turn \
                 WHERE t.chat = ?",
                [key],
            )?
            .into_iter()
            .collect(),
            sites: by_turn(
                db,
                "SELECT s.turn,s.snapshot FROM turn_site s \
                 JOIN turn t ON t.seq=s.turn WHERE t.chat=?",
                [key],
            )?
            .into_iter()
            .collect(),
            sent: by_turn(
                db,
                "SELECT s.turn, s.at FROM turn_sent s \
                 JOIN turn t ON t.seq = s.turn WHERE t.chat = ?",
                [key],
            )?
            .into_iter()
            .collect(),
            stopped: by_turn::<Nothing>(
                db,
                "SELECT s.turn FROM turn_stopped s JOIN turn t ON t.seq = s.turn WHERE t.chat = ?",
                [key],
            )?
            .into_iter()
            .map(|(turn, _)| turn)
            .collect(),
            session: one("SELECT session FROM chat_session WHERE chat = ?")?,
            effort: one("SELECT effort FROM chat_effort WHERE chat = ?")?.unwrap_or_default(),
            context: context(db, key)?,
        })
    }

    /// What was said, as the page shows it.
    fn messages(&self, shown: &Shown) -> anyhow::Result<Vec<Value>> {
        let mut messages = Vec::with_capacity(self.turns.len() * 2);
        for turn in &self.turns {
            let seq = turn.seq;
            let mut asked = json!({"role": "user", "content": turn.message});
            if let Some(at) = self.sent.get(&seq).filter(|at| **at > 0) {
                asked["sent"] = (*at).into();
            }
            let mut answer = json!({"role": "assistant", "content": shown.reply(&turn.reply)?});
            for (name, value) in &turn.completed {
                answer[name] = value.clone();
            }
            answer["request"] = match turn.request.as_deref() {
                Some(request) if !request.is_empty() => request.into(),
                _ => format!("legacy-{seq}").into(),
            };
            if let Some(images) = self.images.get(&seq) {
                answer["reply_images"] = images.clone().into();
            }
            if let Some(steps) = listed(self.steps.get(&seq), |kept| shown.steps(kept))? {
                answer["steps"] = steps;
            } else if self.deferred.contains(&seq) {
                answer["deferred_steps"] = true.into();
            }
            if let Some(site) = self.sites.get(&seq) {
                let site: Value = serde_json::from_str(site)?;
                if site.is_object() {
                    answer["site"] = site;
                }
            }
            if let Some(todos) = listed(self.todos.get(&seq), |kept| shown.todos(kept))? {
                answer["todos"] = todos;
            }
            if self.stopped.contains(&seq) {
                answer["stopped"] = true.into();
            }
            messages.extend([asked, answer]);
        }
        Ok(messages)
    }
}

/// A list that is kept. One saved empty counts: Jarvis cleared it. A damaged one does not.
fn listed(
    kept: Option<&String>,
    read: impl FnOnce(&str) -> anyhow::Result<Vec<Value>>,
) -> anyhow::Result<Option<Value>> {
    let Some(kept) = kept else {
        return Ok(None);
    };
    let rows = read(kept)?;
    Ok((!rows.is_empty() || kept == "[]").then(|| rows.into()))
}

/// What a row says after the turn it is about.
trait Told: Sized {
    fn read(row: &Row<'_>) -> rusqlite::Result<Self>;
}

impl Told for String {
    fn read(row: &Row<'_>) -> rusqlite::Result<Self> {
        row.get(1)
    }
}

impl Told for i64 {
    fn read(row: &Row<'_>) -> rusqlite::Result<Self> {
        row.get(1)
    }
}

struct Picture(Value);

impl Told for Picture {
    fn read(row: &Row<'_>) -> rusqlite::Result<Self> {
        let (id, caption): (String, String) = (row.get(1)?, row.get(2)?);
        Ok(Self(json!({"id": id, "caption": caption})))
    }
}

struct Nothing;

impl Told for Nothing {
    fn read(_: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self)
    }
}

fn by_turn<T: Told>(
    db: &Transaction<'_>,
    sql: &str,
    values: impl rusqlite::Params,
) -> rusqlite::Result<Vec<(i64, T)>> {
    db.prepare_cached(sql)?
        .query_map(values, |row| Ok((row.get(0)?, T::read(row)?)))?
        .collect()
}

/// What is measured of a reply, without what cannot be true.
fn completed(at: ValueRef<'_>, seconds: ValueRef<'_>, rate: ValueRef<'_>) -> Map<String, Value> {
    let mut kept = Map::new();
    let ValueRef::Integer(at) = at else {
        return kept;
    };
    if at <= 0 {
        return kept;
    }
    kept.insert("sent".to_owned(), at.into());
    let mut timings = Map::new();
    let mut keep = |name: &str, value, can_be: fn(f64) -> bool| {
        // The column keeps every number as a float.
        if let ValueRef::Real(number) = value
            && number.is_finite()
            && can_be(number)
        {
            timings.insert(name.to_owned(), number.into());
        }
    };
    keep("reply_s", seconds, |seconds| seconds >= 0.0);
    keep("tps", rate, |rate| rate > 0.0);
    if !timings.is_empty() {
        kept.insert("timings".to_owned(), timings.into());
    }
    kept
}

/// How much of the model's context the last measured request used.
fn context(db: &Transaction<'_>, key: &str) -> rusqlite::Result<Option<Value>> {
    let measured = db
        .prepare_cached("SELECT used, window FROM chat_context WHERE chat = ?")?
        .query_row([key], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?))
        })
        .optional()?;
    let Some((used, window)) = measured else {
        return Ok(None);
    };
    let mut context = json!({"used": used, "window": window});
    let detail = db
        .prepare_cached(
            "SELECT estimated,active FROM turn_link l JOIN turn t ON t.seq=l.turn \
             WHERE t.chat=? AND (active IS NOT NULL OR estimated) ORDER BY seq DESC LIMIT 1",
        )?
        .query_row([key], |row| {
            Ok((row.get::<_, i64>(0)?, row.get::<_, Option<i64>>(1)?))
        })
        .optional()?;
    if let Some((estimated, turns)) = detail {
        if estimated != 0 {
            context["estimated"] = true.into();
        }
        if let Some(turns) = turns {
            context["turns"] = turns.into();
        }
    }
    Ok(Some(context))
}
