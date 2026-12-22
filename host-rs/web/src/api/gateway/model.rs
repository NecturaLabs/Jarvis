//! The model server on this PC, as a computer's calls reach it: with the owner's key, and without
//! a word of which model answers.

use std::{
    sync::{
        Mutex, PoisonError,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use anyhow::Context as _;
use bytes::Bytes;
use http::{Method, Request, header};
use http_body_util::{BodyExt as _, Full};
use hyper::{
    body::Incoming,
    client::conn::http1::{self, SendRequest},
};
use hyper_util::rt::TokioIo;
use serde::Deserialize;
use tokio::{net::TcpStream, time::timeout};

/// A connection that nothing used for longer is not used again.
const IDLE: Duration = Duration::from_secs(5);
const MOST_IDLE: usize = 4;

/// Where it is, from the Python server. It has no `Debug`, which would show the key.
#[derive(Deserialize)]
pub struct Told {
    /// `http://127.0.0.1:8080/v1`, always on this PC.
    pub address: String,
    pub key: String,
    /// The longest wait for a connection or for the next piece of an answer.
    pub patience_s: f64,
}

/// Why there is no answer.
#[derive(Debug, PartialEq)]
pub enum Trouble {
    /// Nothing was sent: there was no connection.
    Unreached,
    Lost,
}

pub struct Model {
    /// Host and port.
    at: String,
    /// What each path begins with.
    base: String,
    key: String,
    patience: Duration,
    idle: Mutex<Vec<(Instant, SendRequest<Full<Bytes>>)>>,
}

/// An answer whose body is still to come. Dropping it ends the connection, and with it the reply.
pub struct Reply {
    pub status: u16,
    /// `Retry-After`, when it is a number of seconds.
    pub retry_after: Option<String>,
    body: Incoming,
    sender: SendRequest<Full<Bytes>>,
    patience: Duration,
}

impl TryFrom<Told> for Model {
    type Error = anyhow::Error;

    fn try_from(told: Told) -> anyhow::Result<Self> {
        let rest = told.address.strip_prefix("http://").context("not http")?;
        let (at, base) = rest.split_once('/').unwrap_or((rest, ""));
        let base = base.trim_end_matches('/');
        Ok(Self {
            at: if at.contains(':') {
                at.to_owned()
            } else {
                format!("{at}:80")
            },
            base: if base.is_empty() {
                String::new()
            } else {
                format!("/{base}")
            },
            key: format!("Bearer {}", told.key),
            patience: Duration::try_from_secs_f64(told.patience_s)?,
            idle: Mutex::default(),
        })
    }
}

impl Model {
    /// Sends a request and waits for the head of the answer. From when it `begins`, the model server
    /// may be at work on it.
    pub async fn ask(
        &self,
        method: Method,
        path: &str,
        body: Bytes,
        begins: &AtomicBool,
    ) -> Result<Reply, Trouble> {
        let mut request = Request::builder()
            .method(method)
            .uri(format!("{}{path}", self.base))
            .header(header::HOST, &self.at)
            .header(header::AUTHORIZATION, &self.key)
            .header(header::CONTENT_TYPE, "application/json")
            .body(Full::new(body))
            .map_err(|_| Trouble::Lost)?;
        loop {
            let (mut sender, is_new) = match self.kept() {
                Some(sender) => (sender, false),
                None => (self.connect().await?, true),
            };
            begins.store(true, Ordering::Relaxed);
            let sent = timeout(self.patience, sender.try_send_request(request)).await;
            match sent.map_err(|_| Trouble::Lost)? {
                Ok(reply) => {
                    let retry = reply.headers().get(header::RETRY_AFTER);
                    let retry = retry.and_then(|value| value.to_str().ok()).map(str::trim);
                    let is_number = |retry: &&str| {
                        !retry.is_empty() && retry.bytes().all(|byte| byte.is_ascii_digit())
                    };
                    return Ok(Reply {
                        status: reply.status().as_u16(),
                        retry_after: retry.filter(is_number).map(str::to_owned),
                        body: reply.into_body(),
                        sender,
                        patience: self.patience,
                    });
                }
                Err(mut failed) => match failed.take_message() {
                    // The server closed a kept connection before anything was sent on it.
                    Some(unsent) if !is_new => {
                        begins.store(false, Ordering::Relaxed);
                        request = unsent;
                    }
                    _ => return Err(Trouble::Lost),
                },
            }
        }
    }

    fn kept(&self) -> Option<SendRequest<Full<Bytes>>> {
        let mut idle = self.idle.lock().unwrap_or_else(PoisonError::into_inner);
        idle.retain(|(since, sender)| since.elapsed() < IDLE && !sender.is_closed());
        idle.pop().map(|(_, sender)| sender)
    }

    /// Keeps the connection of an answer that was read to its end.
    pub fn keep(&self, reply: Reply) {
        let mut idle = self.idle.lock().unwrap_or_else(PoisonError::into_inner);
        if idle.len() < MOST_IDLE && !reply.sender.is_closed() {
            idle.push((Instant::now(), reply.sender));
        }
    }

    async fn connect(&self) -> Result<SendRequest<Full<Bytes>>, Trouble> {
        let stream = timeout(self.patience, TcpStream::connect(&self.at)).await;
        let stream = stream.ok().and_then(Result::ok).ok_or(Trouble::Unreached)?;
        let _ = stream.set_nodelay(true);
        let made = http1::handshake(TokioIo::new(stream)).await;
        let (sender, connection) = made.map_err(|_| Trouble::Unreached)?;
        tokio::spawn(async move {
            let _ = connection.await; // whoever reads the answer hears of an error
        });
        Ok(sender)
    }
}

impl Reply {
    pub fn is_refusal(&self) -> bool {
        self.status >= 400
    }

    /// The next piece of the body, `None` at its end.
    pub async fn piece(&mut self) -> Result<Option<Bytes>, Trouble> {
        loop {
            let frame = timeout(self.patience, self.body.frame()).await;
            match frame.map_err(|_| Trouble::Lost)? {
                None => return Ok(None),
                Some(Err(_)) => return Err(Trouble::Lost),
                Some(Ok(frame)) => {
                    if let Ok(piece) = frame.into_data() {
                        return Ok(Some(piece));
                    }
                }
            }
        }
    }

    /// All that is left of the body.
    pub async fn rest(&mut self) -> Result<Vec<u8>, Trouble> {
        let mut whole = Vec::new();
        while let Some(piece) = self.piece().await? {
            whole.extend_from_slice(&piece);
        }
        Ok(whole)
    }
}
