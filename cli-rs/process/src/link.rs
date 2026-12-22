//! The line to the other program: who may say what, and when.
use crate::messages::{Message, Start, VERSION};
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    io::{BufRead, Read, Write},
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
/// Every other line.
const MAX_SHORT: usize = 256 * 1024;
const HEARTBEAT: Duration = Duration::from_secs(10);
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
    /// Questions the engine no longer waits for.
    withdrawn: HashSet<String>,
    steers: Vec<(String, String)>,
}

pub struct Link {
    pub cancel: AtomicBool,
    pub revoked: AtomicBool,
    gone: AtomicBool,
    open: Mutex<Open>,
    /// Why this process no longer trusts the line.
    broken: Mutex<Option<&'static str>>,
    count: AtomicU64,
    inbox: Mutex<Receiver<Incoming>>,
}

fn held<T>(lock: &Mutex<T>) -> MutexGuard<'_, T> {
    lock.lock().unwrap_or_else(|error| error.into_inner())
}

impl Link {
    pub fn open() -> Arc<Self> {
        let (tx, rx) = channel();
        let link = Arc::new(Self {
            cancel: AtomicBool::new(false),
            revoked: AtomicBool::new(false),
            gone: AtomicBool::new(false),
            open: Mutex::default(),
            broken: Mutex::default(),
            count: AtomicU64::new(0),
            inbox: Mutex::new(rx),
        });
        let reader = link.clone();
        std::thread::spawn(move || reader.listen(&tx));
        let heart = link.clone();
        std::thread::spawn(move || heart.beat());
        link
    }

    pub fn active(&self) -> bool {
        !self.revoked.load(Ordering::Acquire) && !self.gone.load(Ordering::Acquire)
    }

    /// The next message for whoever is free. None once nothing more can come.
    pub fn next(&self) -> Option<Incoming> {
        held(&self.inbox).recv().ok()
    }

    pub fn send(&self, message: &Value) {
        let mut line = message.to_string();
        line.push('\n');
        let mut out = std::io::stdout().lock();
        if out
            .write_all(line.as_bytes())
            .and_then(|()| out.flush())
            .is_err()
        {
            self.end();
        }
    }

    /// Send with the number of the request in progress.
    pub fn tell(&self, kind: &str, mut fields: Value) {
        fields["type"] = json!(kind);
        fields["request"] = json!(held(&self.open).request);
        self.send(&fields);
    }

    /// How the process ends, once the other side is gone or sent something it may not.
    pub fn ended(&self) -> Option<ExitCode> {
        if !self.gone.load(Ordering::Acquire) {
            return None;
        }
        let broken = *held(&self.broken);
        Some(broken.map_or(ExitCode::SUCCESS, |text| {
            self.send(&json!({"type":"error","text":text}));
            ExitCode::from(2)
        }))
    }

    fn end(&self) {
        self.gone.store(true, Ordering::Release);
        self.cancel.store(true, Ordering::Release);
    }

    pub fn finish(&self, request: &str, mut fields: Value) {
        fields["type"] = json!("finish");
        fields["request"] = json!(request);
        let mut open = held(&self.open);
        open.request = None;
        open.last = Some(request.to_owned());
        open.questions.clear();
        open.withdrawn.clear();
        open.steers.clear();
        drop(open);
        self.send(&fields);
    }

    pub fn steers(&self) -> Vec<String> {
        let steers = std::mem::take(&mut held(&self.open).steers);
        if steers.is_empty() {
            return vec![];
        }
        let (ids, words): (Vec<_>, _) = steers.into_iter().unzip();
        self.tell("steered", json!({"ids":ids}));
        words
    }

    /// Ask the other side something and hand each answer to `take`, until it returns a value.
    /// Without one in time, or after a stop, the question is withdrawn. `settle` is how long an
    /// answer may still come then, for work that was already under way.
    pub fn ask<T>(
        &self,
        kind: &str,
        mut fields: Value,
        wait: Option<Duration>,
        settle: Duration,
        mut take: impl FnMut(Message) -> Option<T>,
    ) -> Option<T> {
        if self.cancel.load(Ordering::Acquire) {
            return None;
        }
        let id = format!("q{}", self.count.fetch_add(1, Ordering::Relaxed) + 1);
        held(&self.open).questions.insert(id.clone());
        fields["id"] = json!(id);
        self.tell(kind, fields);
        let mut end = wait.map(|wait| Instant::now() + wait);
        let mut settling = false;
        let inbox = held(&self.inbox);
        loop {
            if !settling && self.cancel.load(Ordering::Acquire) {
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
                Ok(Incoming::Answer(to, message)) if to == id => {
                    if let Some(value) = take(message) {
                        held(&self.open).questions.remove(&id);
                        return Some(value);
                    }
                }
                Ok(_) => {}
                Err(RecvTimeoutError::Timeout) if end.is_none() => {}
                Err(RecvTimeoutError::Timeout) => break,
                Err(RecvTimeoutError::Disconnected) => self.end(),
            }
        }
        let mut open = held(&self.open);
        open.questions.remove(&id);
        open.withdrawn.insert(id.clone());
        drop(open);
        if !settling {
            self.tell("cancel", json!({"id":id}));
        }
        None
    }

    fn beat(&self) {
        loop {
            std::thread::sleep(HEARTBEAT);
            let request = held(&self.open).request.clone();
            if request.is_some() {
                self.send(&json!({"type":"alive","request":request}));
            }
        }
    }

    fn listen(&self, inbox: &Sender<Incoming>) {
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
                    if inbox.send(message).is_err() {
                        return;
                    }
                }
                Ok(None) => {}
                Err(text) => break Some(text),
            }
        };
        *held(&self.broken) = broken;
        self.end();
        let _ = inbox.send(Incoming::Wake);
        // The request ends at its next look at `cancel`. Never outlive the other side for long.
        std::thread::sleep(GRACE);
        std::process::exit(1);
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
        let mut open = held(&self.open);
        if let Message::Hello { versions } = &message {
            if open.greeted || !versions.contains(&VERSION) {
                return Err("No protocol version in common.");
            }
            open.greeted = true;
            self.send(
                &json!({"type":"hello","version":VERSION,"engine":env!("CARGO_PKG_VERSION")}),
            );
            return Ok(None);
        }
        if !open.greeted {
            return Err("Say hello first.");
        }
        let (request, id) = match &message {
            Message::Hello { .. } => unreachable!("answered above"),
            Message::Start(start) => {
                if open.request.is_some() {
                    return Err("One request at a time.");
                }
                open.request = Some(start.request.clone());
                self.cancel.store(false, Ordering::Release);
                self.revoked.store(false, Ordering::Release);
                let Message::Start(start) = message else {
                    unreachable!("matched above")
                };
                return Ok(Some(Incoming::Start(start)));
            }
            Message::ModelDelta { request, id, .. }
            | Message::ModelResult { request, id, .. }
            | Message::ModelError { request, id, .. }
            | Message::ToolResult { request, id, .. }
            | Message::Pages { request, id, .. }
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
            Message::Steer { id, text, .. } => open.steers.push((id, text)),
            Message::Revoked { .. } => {
                self.revoked.store(true, Ordering::Release);
                self.cancel.store(true, Ordering::Release);
            }
            _ => self.cancel.store(true, Ordering::Release),
        }
        Ok(Some(Incoming::Wake))
    }
}
