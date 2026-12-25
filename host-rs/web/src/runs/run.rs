//! A request that runs: its events, the words added to it, and what is kept to go on after a restart.

use std::{
    io,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, MutexGuard, PoisonError, atomic::AtomicBool},
};

use jarvis_engine::agent::woken_by;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json, value::RawValue};

use super::{
    feed::{Feed, Named},
    files,
    inbox::Inbox,
    line::Manner,
    log::Log,
};

/// The version of `Meta` that both servers read.
const VERSION: u32 = 1;
const REPLACED: &[u8] = b"replaced";

/// What is kept of a request to go on with it: `webchat/run_meta.py` reads the same file.
#[derive(Deserialize, Serialize)]
pub struct Meta {
    version: u32,
    pub chat: String,
    pub request: String,
    /// How it reads in the chat, and to the model.
    pub display: String,
    prompt: String,
    pub effort: String,
    /// Where the user is, or "" for where this computer is.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub timezone: String,
    pub web_owner: bool,
    /// The chat's transcript.
    pub session: String,
    sent_ms: i64,
    pub started_at: f64,
    pub title: String,
    resumes: u32,
    /// The chat was there before.
    pub existing: bool,
    pub checkpoint: Option<Box<RawValue>>,
    pub images: Vec<String>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    reconcile: bool,
    /// The entry of the queue that it was. The Python server reads past it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub queued: Option<Value>,
    /// The IDs of the added words that the agent took, and how many of them the checkpoint has.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub took: Vec<String>,
    #[serde(default, skip_serializing_if = "is_zero")]
    pub in_checkpoint: usize,
}

#[expect(clippy::trivially_copy_pass_by_ref, reason = "serde asks for it")]
fn is_zero(count: &usize) -> bool {
    *count == 0
}

/// What a new request is kept with.
pub struct New {
    pub chat: String,
    pub request: String,
    pub display: String,
    pub prompt: String,
    pub effort: String,
    pub timezone: String,
    pub web_owner: bool,
    pub session: String,
    pub title: String,
    pub existing: bool,
    pub images: Vec<String>,
    pub queued: Option<Value>,
}

impl Meta {
    #[expect(
        clippy::cast_possible_truncation,
        reason = "a time in milliseconds fits"
    )]
    pub fn new(new: New) -> Self {
        let now = crate::store::clock();
        Self {
            version: VERSION,
            chat: new.chat,
            request: new.request,
            display: new.display,
            prompt: new.prompt,
            effort: new.effort,
            timezone: new.timezone,
            web_owner: new.web_owner,
            session: new.session,
            sent_ms: (now * 1000.0) as i64,
            started_at: now,
            title: new.title,
            resumes: 0,
            existing: new.existing,
            checkpoint: None,
            images: new.images,
            reconcile: false,
            queued: new.queued,
            took: Vec::new(),
            in_checkpoint: 0,
        }
    }

    /// The seconds that the request had worked before it was cut.
    pub fn worked(&self) -> Option<f64> {
        #[derive(Deserialize)]
        struct Worked {
            elapsed_s: f64,
        }
        let checkpoint = self.checkpoint.as_ref()?;
        serde_json::from_str::<Worked>(checkpoint.get())
            .ok()
            .map(|worked| worked.elapsed_s)
    }

    pub fn raw(&self) -> serde_json::Result<Box<RawValue>> {
        serde_json::value::to_raw_value(self)
    }
}

/// A request that runs, for its page, its queue and its own life.
pub struct Run {
    pub profile: String,
    pub chat: String,
    pub request: String,
    /// The browser session that sent it, which no page is told.
    pub session: String,
    /// It sums its chat up: no words can be added.
    pub is_command: bool,
    pub feed: Arc<Feed>,
    pub inbox: Inbox,
    /// It is over, and what it left for its chat's queue is there.
    pub is_settled: AtomicBool,
    log: Mutex<Log>,
    /// Where its `Meta` is kept, while the next start may go on with it.
    file: Mutex<Option<PathBuf>>,
}

/// Whose a run is.
pub struct Owner {
    pub profile: String,
    pub session: String,
    pub is_command: bool,
}

/// The folder of an account's runs.
pub fn folder(root: &Path, profile: &str) -> PathBuf {
    root.join("runs").join(profile)
}

/// The chat and the request that a file is of. Once a file was only named by its chat.
pub fn names_of(file: &Path) -> Option<(&str, &str)> {
    let name = file.file_stem()?.to_str()?;
    Some(name.split_once('.').unwrap_or((name, "")))
}

pub fn events_of(file: &Path) -> PathBuf {
    file.with_extension("ndjson")
}

/// Where it is noted that someone stopped a request, with `REPLACED` in it when another message was
/// sent in its place. `webchat/run_meta.py` looks for the same.
fn stop_of(file: &Path) -> PathBuf {
    file.with_extension("stopped")
}

/// How a request was stopped whose end a crash cut off, if it was.
pub fn stopped(file: &Path) -> Option<Manner> {
    let noted = std::fs::read(stop_of(file)).ok()?;
    Some(Manner {
        settles: false,
        replaces: noted == REPLACED,
    })
}

/// Where a request is kept. A command is not: it is no message that could go on.
pub fn file_of(folder: &Path, meta: &Meta) -> PathBuf {
    folder.join(format!("{}.{}.json", meta.chat, meta.request))
}

/// Removes what is kept of a request that is over: itself, its events and its pictures.
pub fn forget(file: &Path) {
    let events = events_of(file);
    let cursor = events.with_extension("cursor");
    for file in [file, &events, &cursor, &stop_of(file)] {
        let _ = files::remove(file); // one that stays is found at the next start, and goes then
    }
    discard_pictures(file);
}

/// Removes what a crash left in an account's folder of requests that were over, or of a file that was
/// being written.
pub fn sweep(folder: &Path) {
    for entry in std::fs::read_dir(folder).into_iter().flatten().flatten() {
        let file = entry.path();
        let kind = file.extension().and_then(|kind| kind.to_str());
        if kind == Some("tmp") {
            let _ = files::remove(&file);
        } else if matches!(kind, Some("ndjson" | "cursor" | "pictures" | "stopped"))
            && !file.with_extension("json").exists()
        {
            forget(&file.with_extension("json"));
        }
    }
}

fn discard_pictures(file: &Path) {
    let folder = file.with_extension("pictures");
    let is_folder = folder.symlink_metadata().is_ok_and(|info| info.is_dir());
    if !is_folder {
        return;
    }
    for entry in std::fs::read_dir(&folder).into_iter().flatten().flatten() {
        let path = entry.path();
        let is_named = path
            .file_stem()
            .and_then(|name| name.to_str())
            .is_some_and(crate::api::is_id);
        let is_picture = path
            .extension()
            .is_some_and(|kind| kind == "png" || kind == "jpg");
        if is_named && is_picture {
            let _ = std::fs::remove_file(path);
        }
    }
    let _ = std::fs::remove_dir(folder); // only when nothing else is in it
}

impl Run {
    /// A run that begins, kept in `file` unless a restart ends it.
    pub fn new(owner: Owner, meta: &Meta, file: Option<PathBuf>) -> Arc<Self> {
        let log = Log::new(&meta.request, file.as_deref().map(events_of));
        Self::with(owner, meta, file, log)
    }

    /// A run that a restart cut, with the events of before.
    pub fn restore(owner: Owner, meta: &Meta, file: PathBuf) -> io::Result<Arc<Self>> {
        let mut kept = Vec::new();
        let events = events_of(&file);
        let log = Log::restore(&meta.request, events, |seq, line| kept.push((seq, line)))?;
        let run = Self::with(owner, meta, Some(file), log);
        for (seq, line) in kept {
            run.feed.keep(seq, line);
        }
        Ok(run)
    }

    fn with(owner: Owner, meta: &Meta, file: Option<PathBuf>, log: Log) -> Arc<Self> {
        Arc::new(Self {
            profile: owner.profile,
            chat: meta.chat.clone(),
            request: meta.request.clone(),
            session: owner.session,
            is_command: owner.is_command,
            feed: Feed::new(Named {
                chat: meta.chat.clone(),
                title: meta.title.clone(),
                started_at: meta.started_at,
                request: meta.request.clone(),
                words: woken_by(&meta.display).unwrap_or_else(|| meta.display.clone()),
                is_woken: woken_by(&meta.display).is_some(),
                file: file.as_deref().map(events_of),
            }),
            inbox: Inbox::default(),
            is_settled: AtomicBool::new(false),
            log: Mutex::new(log),
            file: Mutex::new(file),
        })
    }

    fn log(&self) -> MutexGuard<'_, Log> {
        self.log.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn file(&self) -> MutexGuard<'_, Option<PathBuf>> {
        self.file.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Makes the next event: it is numbered, kept and given to every page. Nothing is made once the
    /// run was cut or is closed.
    pub fn make(&self, kind: &str, values: Map<String, Value>) {
        let title = values
            .get("title")
            .and_then(Value::as_str)
            .filter(|_| kind == "started")
            .map(str::to_owned);
        let mut log = self.log(); // until the pages have it, so that they get all in order
        if let Some(made) = log.make(kind, values) {
            if let Some(title) = title {
                self.feed.call(&title);
            }
            self.feed.pass(&made);
        }
    }

    pub fn tell(&self, kind: &str, values: Value) {
        if let Value::Object(values) = values {
            self.make(kind, values);
        }
    }

    /// Tells the pages which of the added words the agent did not take yet.
    pub fn tell_steers(&self) -> Vec<Value> {
        let waiting = self.steers();
        self.tell("steers", json!({"items": waiting}));
        waiting
    }

    pub fn steers(&self) -> Vec<Value> {
        let waiting = self.inbox.waiting();
        waiting.iter().map(|steer| json!(steer)).collect()
    }

    /// Whether a page means this request, by its ID or its chat. Either may be "".
    pub fn is_named(&self, request: &str, chat: &str) -> bool {
        self.request == request || self.chat == chat
    }

    pub fn is_going(&self) -> bool {
        self.log().is_going()
    }

    /// How it ended, once it did, and how many events it made.
    pub fn ended(&self) -> (Option<&'static str>, u64) {
        let log = self.log();
        (log.ended, log.seq)
    }

    /// Keeps the request as it is now, unless it does not go on any more. Says whether it did: without
    /// it a restart goes on from an earlier point, or not at all.
    pub fn save(&self, meta: &Meta) -> bool {
        let file = self.file();
        let words = file.as_deref().zip(serde_json::to_vec(meta).ok());
        words.is_some_and(|(file, words)| files::write(file, &words).is_ok())
    }

    /// Someone stopped it. A restart does not go on with it, and only keeps what it did.
    pub fn is_stopped(&self, how: Manner) {
        let mut kept = self.file();
        let Some(file) = kept.as_deref() else {
            return;
        };
        let how = if how.replaces { REPLACED } else { b"" };
        if files::write(&stop_of(file), how).is_err() {
            let _ = files::remove(file); // sooner lost than done against someone's will
            *kept = None;
        }
    }

    /// No restart goes on with it: it is over.
    pub fn is_not_to_go_on(&self) {
        if let Some(file) = self.file().take() {
            let _ = files::remove(&file);
            let _ = files::remove(&stop_of(&file));
            discard_pictures(&file);
        }
    }

    /// The service restarts: it makes no more events, and its files stay.
    pub fn suspend(&self) {
        self.log().suspend();
        self.feed.end();
    }

    /// It is over, and what it made is saved elsewhere.
    pub fn close(&self) {
        self.log().remove();
        self.feed.end();
    }
}
