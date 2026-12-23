//! What the log hears of a request: how it ended here, never what it was for.
//!
//! Each has one line, as the Python server would write it when it serves alone. For a request that it
//! was handed, its own line is that one, and this program's only says what went wrong beside it.

use std::{
    hash::{BuildHasher as _, RandomState},
    io,
    sync::LazyLock,
    sync::atomic::{AtomicU64, Ordering},
    time::{Duration, Instant},
};

use http::StatusCode;
use jarvis_program::log::{Event, Level, Outcome, Sometimes};

use crate::{
    api::Halt,
    door::{Answered, Wanted},
};

/// A request that only read and took this long is worth a line.
const SLOW: Duration = Duration::from_millis(2000);

/// The way a request came.
#[derive(Clone, Copy, Debug)]
pub enum Via {
    Http1,
    Http2,
    Http3,
}

impl Via {
    fn name(self) -> &'static str {
        match self {
            Self::Http1 => "h1",
            Self::Http2 => "h2",
            Self::Http3 => "h3",
        }
    }
}

/// How a sign-in ended, or how another account was linked to the one signed in.
#[derive(Debug)]
pub struct SignIn {
    pub provider: String,
    pub outcome: Outcome,
    pub linking: bool,
}

/// One request. Its line is written when this is dropped, so also when its connection ends first.
pub struct Told {
    pub id: String,
    /// Whose request it is, where this program knows, or "".
    pub account: String,
    via: Via,
    began: Instant,
    ended: (Outcome, &'static str),
    /// An answer that is made while it is sent, for the line at its end.
    sending: Option<(Wanted, StatusCode)>,
}

impl Told {
    pub fn new(via: Via) -> Self {
        Self {
            id: new_id(),
            account: String::new(),
            via,
            began: Instant::now(),
            ended: (Outcome::Stopped, ""),
            sending: None,
        }
    }

    pub fn ok(&mut self) {
        self.ended = (Outcome::Ok, "");
    }

    /// Logs a request that this program answered instead of the Python server, as that logs its own
    /// (`weblog.Exchange`): one that only read, quickly and well, is a measurement.
    pub fn answered(&self, wanted: &Wanted, status: StatusCode) {
        let is_read = matches!(wanted.method, "GET" | "HEAD" | "OPTIONS");
        let (level, outcome) = if status.is_server_error() {
            (Level::Warning, Outcome::Failed)
        } else if status.is_client_error() {
            (Level::Info, Outcome::Refused)
        } else if is_read && self.began.elapsed() < SLOW {
            (Level::Debug, Outcome::Ok)
        } else {
            (Level::Info, Outcome::Ok)
        };
        self.line(wanted, level)
            .count("status", status.as_u16().into())
            .outcome(outcome)
            .write();
    }

    /// As `answered`, once the answer is sent or its reader is gone.
    pub fn sending(&mut self, wanted: &Wanted, status: StatusCode) {
        self.sending = Some((wanted.clone(), status));
    }

    /// Logs a request that changed something and then failed, so that it has no answer.
    pub fn unfinished(&mut self, wanted: &Wanted, error: &anyhow::Error) {
        self.failed("not-finished");
        self.line(wanted, Level::Warning)
            .outcome(Outcome::Failed)
            .error(kind(error))
            .write();
    }

    /// What becomes of a request that has no answer here.
    pub fn halted(&mut self, wanted: &Wanted, halt: Halt) -> Answered {
        match halt {
            Halt::HandOn => Answered::HandOn,
            Halt::Broken(error) => {
                self.unfinished(wanted, &error);
                Answered::Failed
            }
        }
    }

    pub fn sign_in(&self, wanted: &Wanted, sign_in: &SignIn) {
        self.of_account(Event::new(
            Level::Info,
            "web.signin.ended",
            "A sign-in ended",
        ))
        .request(self.named(wanted).0)
        .code("provider", &sign_in.provider)
        .outcome(sign_in.outcome)
        .flag("linking", sign_in.linking)
        .write();
    }

    fn line(&self, wanted: &Wanted, level: Level) -> Event {
        let (id, came_as) = self.named(wanted);
        let line = self
            .of_account(Event::new(
                level,
                "web.request.ended",
                "A web request ended",
            ))
            .request(id)
            .code("method", wanted.method)
            .code("route", route(&wanted.path))
            .took(self.began.elapsed());
        match came_as {
            Some(first) => line.code("came_as", first),
            None => line,
        }
    }

    fn of_account(&self, line: Event) -> Event {
        if self.account.is_empty() {
            line
        } else {
            line.code("account", &self.account)
        }
    }

    /// The ID the client gave the request, with the one it had before; or that one alone.
    pub fn named<'a>(&'a self, wanted: &'a Wanted) -> (&'a str, Option<&'a str>) {
        let said = wanted
            .call
            .as_ref()
            .map_or("", |call| call.request.as_str());
        if is_id(said) && said != self.id {
            (said, Some(&self.id))
        } else {
            (&self.id, None)
        }
    }

    /// The request broke a limit or a rule, whose code is `why`.
    pub fn refused(&mut self, why: &'static str) {
        self.ended = (Outcome::Refused, why);
    }

    /// Something of Jarvis's own failed: `why` is a code for it.
    pub fn failed(&mut self, why: &'static str) {
        self.ended = (Outcome::Failed, why);
    }
}

impl Drop for Told {
    fn drop(&mut self) {
        if let Some((wanted, status)) = self.sending.take() {
            self.answered(&wanted, status);
        }
        let (outcome, why) = self.ended;
        let level = match outcome {
            Outcome::Failed => Level::Warning,
            Outcome::Refused => Level::Info,
            _ => Level::Debug,
        };
        let mut line = Event::new(level, "front.request.ended", "A request left the front")
            .request(&self.id)
            .code("via", self.via.name())
            .outcome(outcome)
            .took(self.began.elapsed());
        if !why.is_empty() {
            line = line.error(why);
        }
        line.write();
        rest(false);
    }
}

/// An address as the log names it. What someone shared is known by its link, which stays out.
fn route(path: &str) -> &str {
    const SHARED: [(&str, &str); 3] = [("/a/", "/a/*"), ("/s/", "/s/*"), ("/sites/", "/sites/*")];
    let mut shared = SHARED.iter();
    let found = shared.find(|(begin, _)| path.starts_with(begin));
    found.map_or(path, |(_, name)| name)
}

/// As `patterns.request` in the contract.
fn is_id(said: &str) -> bool {
    (8..=32).contains(&said.len())
        && said
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

/// What kind of error it was: its words may name a file or repeat what was asked.
fn kind(error: &anyhow::Error) -> String {
    if let Some(error) = error.downcast_ref::<rusqlite::Error>() {
        let code = error.sqlite_error_code();
        return code.map_or_else(|| "sqlite".to_owned(), |code| format!("sqlite:{code:?}"));
    }
    match error.downcast_ref::<io::Error>() {
        Some(error) => format!("io:{:?}", error.kind()),
        None => "unexpected".to_owned(),
    }
}

/// An ID no other request of these days has. It names a request in the logs and opens nothing.
fn new_id() -> String {
    static KEYS: LazyLock<RandomState> = LazyLock::new(RandomState::new);
    static COUNT: AtomicU64 = AtomicU64::new(0);
    format!(
        "{:016x}",
        KEYS.hash_one(COUNT.fetch_add(1, Ordering::Relaxed))
    )
}

/// A limit or a rule said no: `what` was asked for, and the code of the reason.
pub fn refused(request: &str, account: Option<&String>, what: &str, why: &str) {
    let line = Event::new(Level::Info, "web.refused", "Something was refused")
        .request(request)
        .code("what", what)
        .code("reason", why)
        .outcome(if why == "upstream" {
            Outcome::Failed // it is the model server that did not answer
        } else {
            Outcome::Refused
        });
    match account {
        Some(account) => line.code("account", account).write(),
        None => line.write(),
    }
}

/// A message could not be started. Its page hears that it is not saved.
pub fn not_started(request: &str, account: &str, error: &anyhow::Error) {
    let line = "A message could not start";
    let event = Event::new(Level::Error, "web.run.not_started", line);
    failed(event, request, account, error);
}

/// Chats could not be deleted. They stay, with what waits in them, and their page hears so.
pub fn not_deleted(request: &str, account: &str, error: &anyhow::Error) {
    let line = "Chats could not be deleted";
    let event = Event::new(Level::Error, "web.chats.not_deleted", line);
    failed(event, request, account, error);
}

fn failed(event: Event, request: &str, account: &str, error: &anyhow::Error) {
    event
        .request(request)
        .code("account", account)
        .error(kind(error))
        .outcome(Outcome::Failed)
        .write();
}

/// What there may be so many of at once and no more.
#[derive(Clone, Copy, Debug)]
pub enum Full {
    Http1,
    Http2,
    Http3,
    /// The requests of one HTTP/3 connection.
    Http3Streams,
}

impl Full {
    const ALL: [Self; 4] = [Self::Http1, Self::Http2, Self::Http3, Self::Http3Streams];

    /// The way it came, and what was one too many.
    fn name(self) -> (Via, &'static str) {
        match self {
            Self::Http1 => (Via::Http1, "connection"),
            Self::Http2 => (Via::Http2, "connection"),
            Self::Http3 => (Via::Http3, "connection"),
            Self::Http3Streams => (Via::Http3, "request"),
        }
    }

    fn write(self, times: u64) {
        let (via, what) = self.name();
        Event::new(
            Level::Warning,
            "front.connection.refused",
            "There were too many at once",
        )
        .code("via", via.name())
        .code("what", what)
        .outcome(Outcome::Refused)
        .count("times", times)
        .write();
    }
}

static TURNED_AWAY: [Sometimes; 4] = [const { Sometimes::new() }; 4];

/// One was turned away. Under a flood one line stands for many.
pub fn full(of: Full) {
    if let Some(times) = TURNED_AWAY[of as usize].now() {
        of.write(times);
    }
}

/// Logs the ones turned away that no line stands for yet, once it is time or `at_the_end`.
pub fn rest(at_the_end: bool) {
    for of in Full::ALL {
        if let Some(times) = TURNED_AWAY[of as usize].rest(at_the_end) {
            of.write(times);
        }
    }
}

/// The system gave no connection, such as with too many open files.
pub fn no_connection(error: &io::Error) {
    static LATELY: Sometimes = Sometimes::new();
    if let Some(times) = LATELY.now() {
        Event::new(
            Level::Error,
            "front.accept.failed",
            "The system gave no connection",
        )
        .outcome(Outcome::Failed)
        .error(format_args!("{:?}", error.kind()))
        .count("times", times)
        .write();
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashSet;

    use super::*;

    #[test]
    fn ids_are_all_different_and_as_the_contract_has_them() {
        let ids: HashSet<_> = std::iter::repeat_with(new_id).take(10_000).collect();
        assert_eq!(ids.len(), 10_000);
        assert!(ids.iter().all(|id| {
            id.len() == 16
                && id
                    .bytes()
                    .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
        }));
    }
}
