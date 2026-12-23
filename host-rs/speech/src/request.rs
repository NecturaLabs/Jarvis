//! One request to the speech process, from its first message to its last answer.

use std::{fmt, sync::Arc, time::Duration};

use bytes::Bytes;
use serde_json::{Value, json};
use tokio::time::{Instant, timeout, timeout_at};

use crate::{Client, talk::Talk};

/// How long the process may leave a message unread.
const UNREAD: Duration = Duration::from_secs(10);
/// `SILENT_S` in `speechproc/wire.py`: while it works on a request it says so more often.
pub(crate) const SILENT: Duration = Duration::from_secs(20);
/// No answer, or piece of one, takes longer.
const LONGEST: Duration = Duration::from_secs(900);

/// Why the speech process did not do what it was asked.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Failed {
    /// It is not there, does not take the request or is stuck.
    Down(&'static str),
    /// It went away during the request, which another one may be asked.
    Lost,
    Stopped,
    /// The voice made no sound for the text.
    Nothing,
    /// It could not listen, or not make out what was said.
    Hearing,
    /// It could not do it, by the kind it gives.
    Unable(String),
}

impl fmt::Display for Failed {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str(match self {
            Self::Down(why) => why,
            Self::Lost => "gone",
            Self::Stopped => "stopped",
            Self::Nothing => "nothing-said",
            Self::Hearing => "not-heard",
            Self::Unable(kind) => match &**kind {
                "voice" => "no-voice",
                "too_big" => "too-long",
                _ => "failed",
            },
        })
    }
}

impl std::error::Error for Failed {}

impl Failed {
    /// What an `error` of the process stands for. Its message may name a file, so it goes no further.
    pub(crate) fn of(kind: &str) -> Self {
        match kind {
            "stopped" => Self::Stopped,
            "nothing" => Self::Nothing,
            "hearing" => Self::Hearing,
            "version" => Self::Down("another-version"),
            "busy" => Self::Down("busy"),
            kind => Self::Unable(kind.to_owned()),
        }
    }
}

/// One request. Dropped before its last answer, it ends its connection, and with that the work.
pub struct Request {
    client: Arc<Client>,
    /// Gone once it is over.
    talk: Option<Talk>,
    id: u64,
    /// Its last answer came.
    is_over: bool,
    /// A message is half sent, or what comes makes no sense: nothing else can be said here.
    is_broken: bool,
}

impl Request {
    pub(crate) fn new(client: Arc<Client>, talk: Talk, id: u64) -> Self {
        Self {
            client,
            talk: Some(talk),
            id,
            is_over: false,
            is_broken: false,
        }
    }

    pub fn is_over(&self) -> bool {
        self.is_over || self.is_broken || self.talk.is_none()
    }

    /// Sends one message about it.
    pub async fn send(&mut self, mut words: Value, sound: &[u8]) -> Result<(), Failed> {
        words["id"] = self.id.into();
        let talk = self.talk.as_mut().ok_or(Failed::Lost)?;
        // It stays so when whoever sends this stops waiting.
        self.is_broken = true;
        if !matches!(timeout(UNREAD, talk.say(words, sound)).await, Ok(Ok(()))) {
            return Err(self.lost());
        }
        self.is_broken = false;
        Ok(())
    }

    /// Sends all of `whole`, and that this is all.
    pub async fn give(&mut self, whole: &[u8]) -> Result<(), Failed> {
        for piece in whole.chunks(crate::talk::MOST_BYTES) {
            self.send(json!({}), piece).await?;
        }
        self.send(json!({"end": true}), &[]).await
    }

    fn lost(&mut self) -> Failed {
        self.is_broken = true;
        self.client.was_there();
        Failed::Lost
    }

    /// Its next answer. Whoever stops waiting loses none.
    pub async fn answer(&mut self) -> Result<(Value, Bytes), Failed> {
        let ends = Instant::now() + LONGEST;
        loop {
            let talk = self.talk.as_mut().ok_or(Failed::Lost)?;
            let until = ends.min(Instant::now() + SILENT);
            let (said, sound) = match timeout_at(until, talk.answer()).await {
                Err(_) => {
                    self.is_broken = true;
                    return Err(Failed::Down("silent"));
                }
                Ok(Err(_)) => return Err(self.lost()),
                Ok(Ok(said)) => said,
            };
            if said.get("id").and_then(Value::as_u64) != Some(self.id) {
                return Err(self.lost());
            }
            if said.get("alive") == Some(&true.into()) {
                if Instant::now() >= ends {
                    self.is_broken = true;
                    return Err(Failed::Down("silent"));
                }
                continue;
            }
            if let Some(error) = said.get("error") {
                let kind = error.as_str().unwrap_or_default();
                self.is_over = true;
                self.is_broken = kind == "too_big"; // it closes the connection then
                self.give_back();
                return Err(Failed::of(kind));
            }
            if said.get("done") == Some(&true.into()) {
                self.is_over = true;
                self.give_back();
            }
            return Ok((said, sound));
        }
    }

    /// Lets the next request have the connection.
    fn give_back(&mut self) {
        if let Some(talk) = self.talk.take()
            && !self.is_broken
        {
            self.client.done_with(talk);
        }
    }

    /// Has the process stop, and waits until it did, or `within` is over: then this is false. It may be
    /// called again to go on waiting.
    pub async fn stop(&mut self, within: Duration) -> bool {
        let stops = async {
            if !self.is_over() && self.send(json!({"cancel": true}), &[]).await.is_err() {
                return;
            }
            while !self.is_over() {
                let _ = self.answer().await; // what still comes is for nobody
            }
        };
        timeout(within, stops).await.is_ok()
    }
}
