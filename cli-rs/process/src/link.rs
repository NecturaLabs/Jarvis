//! The line to the other program: who may say what, and when.
use crate::{
    log::{self, Log},
    messages::{Message, Start, VERSION},
};
use jarvis_engine::{Origin, Steer};
use jarvis_log::Outcome;
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    io::{BufRead, Read, StdoutLock, Write},
    process::ExitCode,
    sync::{
        Arc, Mutex, MutexGuard,
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc::{Receiver, RecvTimeoutError, Sender, channel},
    },
    time::{Duration, Instant},
};

/// The longest line, for a start with its chat and pictures. Results may be a quarter of it.
const MAX_LINE: usize = 64 * 1024 * 1024;
const MAX_RESULT: usize = MAX_LINE / 4;
/// Room for the names every message carries besides its fields.
const NAMES: usize = 512;
/// Every other line.
const MAX_SHORT: usize = 256 * 1024;
/// The longest request to the model, which is what the server takes.
const MAX_CALL: usize = jarvis_contracts::LIMITS
    .at("model_call")
    .at("bytes")
    .whole();
/// The longest checkpoint and `finish`. A start has to have room for both and for its own words.
const MAX_STATE: usize = MAX_LINE / 2;
const HEARTBEAT: Duration = Duration::from_secs(10);
/// How often the commands beside the chat are looked at.
const LOOKS: Duration = Duration::from_millis(500);
/// How long a request may take to end after the other side is gone.
const GRACE: Duration = Duration::from_secs(10);

pub enum Incoming {
    Start(Box<Start>),
    /// An answer to a question that is still open.
    Answer(String, Message),
    /// Something changed, such as a stop. The one who waits looks again.
    Wake,
}

#[derive(Default)]
struct Open {
    greeted: bool,
    request: Option<String>,
    /// The request before. Words for it may still be on their way.
    last: Option<String>,
    questions: HashSet<String>,
    /// Answers to questions that nobody waits for yet.
    early: HashMap<String, Message>,
    /// Questions the engine no longer waits for.
    withdrawn: HashSet<String>,
    steers: Vec<(String, Steer)>,
    /// Only words heard in what the computer plays asked for this request so far.
    overheard: bool,
    /// Words the engine took in and has not confirmed yet.
    taken: Vec<String>,
    /// The call that the last checkpoint names as running.
    call: Option<String>,
    /// What the user said yes to since the last tool call.
    approved: Vec<String>,
    /// How long the request waited for what is not its own work.
    waited: Duration,
}

/// Who hears what the engine says.
enum Out {
    /// A program on the other side of the standard output, a line for each message.
    Lines,
    /// This program, which takes each message as it is.
    Memory(Box<dyn Fn(Value) + Send + Sync>),
}

pub struct Link {
    out: Out,
    pub log: Log,
    pub cancel: AtomicBool,
    pub revoked: AtomicBool,
    pub stopped: AtomicBool,
    /// A message of this request was too long to send, so the request cannot go on.
    pub too_long: AtomicBool,
    gone: AtomicBool,
    open: Mutex<Open>,
    /// Why this process no longer trusts the line.
    broken: Mutex<Option<&'static str>>,
    count: AtomicU64,
    inbox: Mutex<Receiver<Incoming>>,
    wake: Sender<Incoming>,
    /// The commands that go on beside the chat.
    pub tasks: jarvis_local::Tasks,
}

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(|error| error.into_inner())
}

/// Commands beside the chat as a message has them.
pub fn shown(tasks: &[jarvis_local::Shown]) -> Value {
    let tasks = tasks.iter().map(|task| {
        json!({"id":task.id,"command":task.command,"line":task.line,
            "seconds":task.began.elapsed().as_secs()})
    });
    tasks.collect()
}

impl Link {
    pub fn open() -> Arc<Self> {
        let link = Arc::new(Self::new(Out::Lines));
        let reader = link.clone();
        std::thread::spawn(move || reader.listen());
        let heart = link.clone();
        std::thread::spawn(move || heart.beat());
        link
    }

    /// One between two parts of this program. There is nobody to greet, and nothing to say that it
    /// is still there.
    pub fn in_memory(hear: impl Fn(Value) + Send + Sync + 'static) -> Arc<Self> {
        let link = Self::new(Out::Memory(Box::new(hear)));
        held(&link.open).greeted = true;
        Arc::new(link)
    }

    fn new(out: Out) -> Self {
        let (tx, rx) = channel();
        Self {
            out,
            log: Log::default(),
            cancel: AtomicBool::new(false),
            revoked: AtomicBool::new(false),
            stopped: AtomicBool::new(false),
            too_long: AtomicBool::new(false),
            gone: AtomicBool::new(false),
            open: Mutex::default(),
            broken: Mutex::default(),
            count: AtomicU64::new(0),
            inbox: Mutex::new(rx),
            wake: tx,
            tasks: jarvis_local::Tasks::default(),
        }
    }

    /// The process was told to end or lost the other side, which is no stop by the user.
    pub fn over(&self) -> bool {
        self.gone.load(Ordering::Acquire)
    }

    /// Why the request ends before its time, if it does, as its log lines say it.
    pub fn cut_off(&self) -> Option<Outcome> {
        let is = |flag: &AtomicBool| flag.load(Ordering::Acquire);
        if is(&self.revoked) {
            Some(Outcome::Refused)
        } else if is(&self.stopped) {
            Some(Outcome::Stopped)
        } else if is(&self.too_long) {
            Some(Outcome::Failed)
        } else if is(&self.gone) {
            Some(Outcome::Cut)
        } else {
            None
        }
    }

    pub fn active(&self) -> bool {
        !self.revoked.load(Ordering::Acquire) && !self.gone.load(Ordering::Acquire)
    }

    /// Hands a message to whoever waits for one.
    pub fn wakes(&self, message: Incoming) {
        let _ = self.wake.send(message);
    }

    /// The next message for whoever is free.
    pub fn next(&self) -> Option<Incoming> {
        held(&self.inbox).recv().ok()
    }

    pub fn send(&self, message: Value) {
        match &self.out {
            Out::Lines => self.write(std::io::stdout().lock(), &message),
            Out::Memory(hear) => hear(message),
        }
    }

    fn write(&self, mut out: StdoutLock<'_>, message: &Value) {
        let mut line = message.to_string();
        line.push('\n');
        if out
            .write_all(line.as_bytes())
            .and_then(|()| out.flush())
            .is_err()
        {
            self.end();
        }
    }

    /// Whether a message to the other side is short enough.
    pub fn fits(kind: &str, fields: &Value) -> bool {
        let most = match kind {
            "model_call" => MAX_CALL,
            "checkpoint" | "finish" => MAX_STATE,
            _ => MAX_RESULT,
        };
        fields.to_string().len() + NAMES <= most
    }

    /// Send with the number of the request in progress. Once the process is told to end nothing
    /// more is told: what an action that is cut off returns is no result, and the request goes on
    /// elsewhere from what the other side has.
    pub fn tell(&self, kind: &str, fields: Value) {
        if !self.over() {
            self.put(kind, fields);
        }
    }
    /// The record of something this process did. The other side gets it also at the end, as no one
    /// else knows of it.
    pub fn record(&self, event: &Value) {
        self.put("audit", json!({"event":event}));
    }
    fn put(&self, kind: &str, mut fields: Value) {
        // In memory only the model server's own limit counts, and its question was measured before.
        if matches!(self.out, Out::Lines) && !Self::fits(kind, &fields) {
            self.too_long.store(true, Ordering::Release);
            return self.cancel.store(true, Ordering::Release);
        }
        fields["type"] = json!(kind);
        fields["request"] = json!(held(&self.open).request);
        self.send(fields);
    }

    /// How the process ends, once the other side is gone or sent something it may not.
    pub fn ended(&self) -> Option<ExitCode> {
        if !self.gone.load(Ordering::Acquire) {
            return None;
        }
        let broken = *held(&self.broken);
        Some(broken.map_or(ExitCode::SUCCESS, |text| {
            let _ = jarvis_log::failed(text);
            self.send(json!({"type":"error","text":text}));
            ExitCode::from(2)
        }))
    }

    /// The other side is gone or told to be. The request ends at its next look at `cancel`.
    pub fn end(&self) {
        // In this order: who sees the cancel can tell that it is no stop by the user.
        let before = self.gone.swap(true, Ordering::AcqRel);
        self.cancel.store(true, Ordering::Release);
        if before {
            return;
        }
        let _ = self.wake.send(Incoming::Wake);
        if matches!(self.out, Out::Memory(_)) {
            return; // this program ends by itself
        }
        // Never outlive the other side for long, whatever the request is doing.
        std::thread::spawn(|| {
            std::thread::sleep(GRACE);
            let _ = jarvis_log::failed("the request did not end in time");
            std::process::exit(1);
        });
    }

    pub fn finish(&self, request: &str, mut fields: Value) {
        fields["type"] = json!("finish");
        fields["request"] = json!(request);
        self.close(request);
        self.send(fields);
    }

    /// The request is over: what is said of it from now on is for nobody.
    pub fn close(&self, request: &str) {
        self.confirm();
        self.withdraw(None);
        let mut open = held(&self.open);
        *open = Open {
            greeted: true,
            last: Some(request.to_owned()),
            ..Open::default()
        };
    }

    /// What the user added since. It is confirmed only once nothing can lose it any more.
    pub fn steering(&self) -> bool {
        // Words of the program's own can wait until the next step.
        let open = held(&self.open);
        open.steers
            .iter()
            .any(|(_, steer)| steer.origin != Origin::Own)
    }
    pub fn steers(&self) -> Vec<Steer> {
        let mut open = held(&self.open);
        let (ids, words): (Vec<_>, _) = std::mem::take(&mut open.steers).into_iter().unzip();
        open.taken.extend(ids);
        words
    }
    pub fn confirm(&self) {
        let ids = std::mem::take(&mut held(&self.open).taken);
        if !ids.is_empty() {
            self.tell("steered", json!({"ids":ids}));
        }
    }

    pub fn wait(&self, length: Duration) {
        held(&self.open).waited += length;
    }
    pub fn waited(&self) -> Duration {
        held(&self.open).waited
    }

    pub fn running(&self, call: Option<String>) {
        held(&self.open).call = call;
    }
    pub fn call(&self) -> Option<String> {
        held(&self.open).call.clone()
    }
    pub fn approve(&self, hash: String) {
        held(&self.open).approved.push(hash);
    }
    pub fn approved(&self) -> Vec<String> {
        std::mem::take(&mut held(&self.open).approved)
    }

    /// No answer is needed any more to what is still open, but for the question that waits.
    fn withdraw(&self, waits: Option<&str>) {
        let mut open = held(&self.open);
        let ids = open.questions.extract_if(|id| Some(id.as_str()) != waits);
        let ids: Vec<_> = ids.collect();
        open.withdrawn.extend(ids.iter().cloned());
        drop(open);
        for id in ids {
            self.tell("cancel", json!({"id":id}));
        }
    }

    /// Send a question. Its answer can be taken later, beside those of others. None if the request
    /// ends anyway.
    pub fn pose(&self, kind: &str, mut fields: Value) -> Option<String> {
        if self.cancel.load(Ordering::Acquire) {
            return None;
        }
        let id = format!("q{}", self.count.fetch_add(1, Ordering::Relaxed) + 1);
        held(&self.open).questions.insert(id.clone());
        fields["id"] = json!(id);
        self.tell(kind, fields);
        if self.too_long.load(Ordering::Acquire) {
            // The other side never heard of it.
            held(&self.open).questions.remove(&id);
            return None;
        }
        Some(id)
    }

    /// Ask the other side something and wait for the answer (`answer`).
    pub fn ask<T>(
        &self,
        kind: &str,
        fields: Value,
        wait: Option<Duration>,
        settle: Duration,
        yields: bool,
        take: impl FnMut(Message) -> Option<T>,
    ) -> Option<T> {
        let id = self.pose(kind, fields)?;
        self.answer(&id, wait, settle, yields, take)
    }

    /// Hand each answer to a question to `take`, until it returns a value. Without one in time, or after a stop, the question is withdrawn. `settle` is how long an
    /// answer may still come then, for work that was already under way. With `yields`, words that
    /// the user adds withdraw it as well.
    pub fn answer<T>(
        &self,
        id: &str,
        wait: Option<Duration>,
        settle: Duration,
        yields: bool,
        mut take: impl FnMut(Message) -> Option<T>,
    ) -> Option<T> {
        let mut end = wait.map(|wait| Instant::now() + wait);
        let mut settling = false;
        // When the other side last said that it had not begun.
        let mut idle = Instant::now();
        let inbox = held(&self.inbox);
        let early = held(&self.open).early.remove(id);
        if let Some(value) = early.and_then(&mut take) {
            held(&self.open).questions.remove(id);
            return Some(value);
        }
        loop {
            if yields && self.steering() {
                break;
            }
            if !settling && self.cancel.load(Ordering::Acquire) {
                self.withdraw(Some(id));
                self.tell("cancel", json!({"id":id}));
                settling = true;
                end = Some(Instant::now() + settle);
            }
            if self.gone.load(Ordering::Acquire) {
                break;
            }
            let left = end.map_or(Duration::from_secs(3600), |end| {
                end.saturating_duration_since(Instant::now())
            });
            match inbox.recv_timeout(left) {
                Ok(Incoming::Answer(to, Message::ModelWaits { .. })) if to == id => {
                    let now = Instant::now();
                    self.wait(now - idle);
                    idle = now;
                    end = if settling {
                        end
                    } else {
                        wait.map(|wait| now + wait)
                    };
                }
                Ok(Incoming::Answer(to, message)) if to == id => {
                    if let Some(value) = take(message) {
                        held(&self.open).questions.remove(id);
                        return Some(value);
                    }
                }
                Ok(Incoming::Answer(to, message)) => {
                    let mut open = held(&self.open);
                    if open.questions.contains(&to) {
                        open.early.insert(to, message);
                    }
                }
                Ok(_) => {}
                Err(RecvTimeoutError::Timeout) if end.is_none() => {}
                Err(RecvTimeoutError::Timeout) => break,
                Err(RecvTimeoutError::Disconnected) => self.end(),
            }
        }
        let mut open = held(&self.open);
        open.questions.remove(id);
        open.withdrawn.insert(id.to_owned());
        drop(open);
        if !settling {
            self.tell("cancel", json!({"id":id}));
        }
        None
    }

    /// Says what runs beside the chat, whenever that changes, and what it has to tell while no request
    /// could take that in.
    pub fn watch(&self) {
        let mut before = vec![];
        while !self.over() {
            std::thread::sleep(LOOKS);
            let now = self.tasks.shown();
            // Together with what a start changes: a request that is on its way gets the news itself.
            let open = held(&self.open);
            let news = if open.request.is_none() {
                self.tasks.notices()
            } else {
                vec![]
            };
            if now != before || !news.is_empty() {
                self.send(json!({"type":"tasks","tasks":shown(&now),"news":news}));
                before = now;
            }
        }
    }

    fn beat(&self) {
        loop {
            std::thread::sleep(HEARTBEAT);
            // Nothing may follow `finish`, which has to wait for the output as well.
            let out = std::io::stdout().lock();
            let request = held(&self.open).request.clone();
            if request.is_some() {
                self.write(out, &json!({"type":"alive","request":request}));
            }
        }
    }

    fn listen(&self) {
        let mut input = std::io::stdin().lock();
        let mut line = Vec::new();
        let broken = loop {
            line.clear();
            let read = input
                .by_ref()
                .take(MAX_LINE as u64 + 1)
                .read_until(b'\n', &mut line);
            match read {
                Ok(0) | Err(_) => break None,
                Ok(_) if line.last() != Some(&b'\n') => break Some("A line was cut or too long."),
                Ok(_) => {}
            }
            match self.route(&line) {
                Ok(Some(message)) => {
                    if self.wake.send(message).is_err() {
                        return;
                    }
                }
                Ok(None) => {}
                Err(text) => break Some(text),
            }
        };
        *held(&self.broken) = broken;
        self.end();
    }

    /// Check one line against what is going on. An error ends the process.
    fn route(&self, line: &[u8]) -> Result<Option<Incoming>, &'static str> {
        let message: Message =
            serde_json::from_slice(line).map_err(|_| "Unknown or malformed message.")?;
        let most = match message {
            Message::Start(_) => MAX_LINE,
            Message::ModelResult { .. } | Message::ToolResult { .. } | Message::Pages { .. } => {
                MAX_RESULT
            }
            _ => MAX_SHORT,
        };
        if line.len() > most {
            return Err("A line was cut or too long.");
        }
        self.take(message)
    }

    /// The same for a message that is no line any more, of this program or another.
    pub fn take(&self, message: Message) -> Result<Option<Incoming>, &'static str> {
        let mut open = held(&self.open);
        if let Message::Hello {
            versions,
            log_level,
        } = &message
        {
            if open.greeted || !versions.contains(&VERSION) {
                return Err("No protocol version in common.");
            }
            open.greeted = true;
            drop(open);
            log::started(log_level);
            self.send(json!({"type":"hello","version":VERSION,"engine":env!("CARGO_PKG_VERSION")}));
            return Ok(None);
        }
        if !open.greeted {
            return Err("Say hello first.");
        }
        let (request, id) = match &message {
            Message::Hello { .. } => unreachable!("answered above"),
            // It may have ended while this was on its way.
            Message::StopTask { id } => {
                self.tasks.stop(id);
                return Ok(None);
            }
            Message::Untold { .. } => {
                if let Message::Untold { news } = message {
                    self.tasks.untold(news);
                }
                return Ok(None);
            }
            Message::Start(start) => {
                if open.request.is_some() {
                    return Err("One request at a time.");
                }
                open.request = Some(start.request.clone());
                open.overheard = start.still_overheard();
                self.cancel.store(self.over(), Ordering::Release);
                for flag in [&self.revoked, &self.stopped, &self.too_long] {
                    flag.store(false, Ordering::Release);
                }
                let Message::Start(start) = message else {
                    unreachable!("matched above")
                };
                return Ok(Some(Incoming::Start(start)));
            }
            Message::ModelDelta { request, id, .. }
            | Message::ModelResult { request, id, .. }
            | Message::ModelError { request, id, .. }
            | Message::ToolResult { request, id, .. }
            | Message::ModelWaits { request, id }
            | Message::Heard { request, id, .. }
            | Message::Saved { request, id }
            | Message::CutArgs { request, id, .. }
            | Message::Pages { request, id, .. }
            | Message::Checked { request, id, .. }
            | Message::Approval { request, id, .. } => (request, Some(id)),
            Message::Steer { request, .. }
            | Message::Stop { request }
            | Message::Revoked { request } => (request, None),
        };
        if open.request.as_ref() != Some(request) {
            // It ended while this was on its way.
            return if open.last.as_ref() == Some(request) {
                Ok(None)
            } else {
                Err("Unknown request.")
            };
        }
        if let Some(id) = id {
            return if open.questions.contains(id) {
                Ok(Some(Incoming::Answer(id.clone(), message)))
            } else if open.withdrawn.contains(id) {
                Ok(None)
            } else {
                Err("Unknown question.")
            };
        }
        match message {
            Message::Steer {
                id,
                text,
                heard,
                origin,
                note,
                granted,
                typed,
                outside,
                ..
            } => {
                let steer = Steer {
                    text,
                    heard,
                    origin,
                    note,
                    granted,
                    typed,
                    outside,
                };
                if !steer.joins(&mut open.overheard) {
                    drop(open);
                    // Never confirmed, so the other side knows that nobody read them.
                    let event = json!({"event":"steer_refused","origin":origin,"id":id});
                    self.tell("audit", json!({"event":event}));
                    return Ok(None);
                }
                open.steers.push((id, steer));
            }
            Message::Revoked { .. } => {
                self.revoked.store(true, Ordering::Release);
                self.cancel.store(true, Ordering::Release);
            }
            _ => {
                self.stopped.store(true, Ordering::Release);
                self.cancel.store(true, Ordering::Release);
            }
        }
        Ok(Some(Incoming::Wake))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A start may still be on its way when the process is told to end.
    #[test]
    fn a_request_that_begins_at_the_end_is_already_cancelled() {
        for gone in [false, true] {
            let link = Link {
                cancel: AtomicBool::new(true),
                revoked: AtomicBool::new(true),
                stopped: AtomicBool::new(true),
                too_long: AtomicBool::new(true),
                gone: AtomicBool::new(gone),
                open: Mutex::new(Open {
                    greeted: true,
                    ..Open::default()
                }),
                ..Link::new(Out::Lines)
            };
            let start = json!({"type":"start","request":"r1","session":"s1","parts":[],"tools":[],
                "mode":"ask","effort":"low","window":32768});
            assert!(link.route(start.to_string().as_bytes()).is_ok());
            assert_eq!(link.cancel.load(Ordering::Acquire), gone);
            // Nothing else of the request before holds for it.
            for flag in [&link.revoked, &link.stopped, &link.too_long] {
                assert!(!flag.load(Ordering::Acquire));
            }
        }
    }
}
