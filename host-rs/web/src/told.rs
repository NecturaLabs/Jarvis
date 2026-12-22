//! What the log hears of a request: how it ended here, never what it was for.
//!
//! The Python server logs each request it is handed, under the same ID. A line of this program is
//! worth more than a measurement only when the request went wrong before, after or beside that.

use std::{
    hash::{BuildHasher as _, RandomState},
    io,
    sync::LazyLock,
    sync::atomic::{AtomicU64, Ordering},
    time::Instant,
};

use jarvis_program::log::{Event, Level, Outcome, Sometimes};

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

/// One request. Its line is written when this is dropped, so also when its connection ends first.
pub struct Told {
    pub id: String,
    via: Via,
    began: Instant,
    ended: (Outcome, &'static str),
}

impl Told {
    pub fn new(via: Via) -> Self {
        Self {
            id: new_id(),
            via,
            began: Instant::now(),
            ended: (Outcome::Stopped, ""),
        }
    }

    pub fn ok(&mut self) {
        self.ended = (Outcome::Ok, "");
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

/// An ID no other request of these days has. It names a request in the logs and opens nothing.
fn new_id() -> String {
    static KEYS: LazyLock<RandomState> = LazyLock::new(RandomState::new);
    static COUNT: AtomicU64 = AtomicU64::new(0);
    format!(
        "{:016x}",
        KEYS.hash_one(COUNT.fetch_add(1, Ordering::Relaxed))
    )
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
