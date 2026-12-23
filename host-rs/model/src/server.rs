//! The model server, on this PC or another machine of the owner's, as a computer's calls reach it: with the owner's key, and without
//! a word of which model answers.

use std::{
    net::SocketAddr,
    path::PathBuf,
    sync::{
        Mutex, PoisonError,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use anyhow::Context as _;
use bytes::Bytes;
use http::{Method, Request, Uri, header};
use http_body_util::{BodyExt as _, Full};
use hyper::{
    body::Incoming,
    client::conn::http1::{self, SendRequest},
};
use hyper_util::rt::TokioIo;
use jarvis_program::address::is_private;
use rustls::pki_types::ServerName;
use serde::Deserialize;
use tokio::{
    io::{AsyncRead, AsyncWrite},
    net::{TcpStream, lookup_host},
    time::timeout,
};

use crate::trust::Trust;

/// A connection that nothing used for longer is not used again.
const IDLE: Duration = Duration::from_secs(5);
const MOST_IDLE: usize = 4;

/// Where it is, from the Python server. It has no `Debug`, which would show the key.
#[derive(Clone, Deserialize)]
pub struct Told {
    /// As `http://127.0.0.1:8080/v1`.
    pub address: String,
    pub key: String,
    /// The longest wait for the next piece of an answer.
    pub patience_s: f64,
    /// The longest wait for a connection.
    pub connect_s: f64,
    /// It is on another machine, which must be on a private network.
    pub is_remote: bool,
    /// Whom to believe who it is, over HTTPS.
    pub certificates: PathBuf,
}

/// Why there is no answer.
#[derive(Debug, PartialEq)]
pub enum Trouble {
    /// Nothing was sent: there was no connection.
    Unreached,
    /// There is no answer.
    Lost,
    /// Its name leads to an address that is not on a private network. Nothing was sent.
    Elsewhere,
    /// The certificates it is to be known by cannot be read. Nothing was sent.
    Untrusted,
}

pub struct Model {
    host: String,
    port: u16,
    /// Both, as a request names them.
    at: String,
    /// What each path begins with.
    base: String,
    key: String,
    patience: Duration,
    connect: Duration,
    is_remote: bool,
    /// Without it nothing is encrypted.
    trust: Option<Trust>,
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
        let address: Uri = told.address.parse()?;
        let authority = address.authority().context("no host")?;
        let is_secret = match address.scheme_str() {
            Some("https") => true,
            Some("http") => false,
            _ => anyhow::bail!("neither http nor https"),
        };
        let host = authority.host().trim_matches(['[', ']']);
        let usual = if is_secret { 443 } else { 80 };
        Ok(Self {
            host: host.to_owned(),
            port: authority.port_u16().unwrap_or(usual),
            at: authority.to_string(),
            base: address.path().trim_end_matches('/').to_owned(),
            key: format!("Bearer {}", told.key),
            patience: Duration::try_from_secs_f64(told.patience_s)?,
            connect: Duration::try_from_secs_f64(told.connect_s)?,
            is_remote: told.is_remote,
            trust: is_secret.then(|| Trust::new(told.certificates)),
            idle: Mutex::default(),
        })
    }
}

impl Model {
    /// The longest wait for the next piece of an answer.
    pub fn patience(&self) -> Duration {
        self.patience
    }

    /// Whether it is on another machine.
    pub fn is_remote(&self) -> bool {
        self.is_remote
    }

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

    /// What the server said, without the key should it repeat that.
    pub fn without_key(&self, said: &str) -> String {
        match self.key.strip_prefix("Bearer ") {
            Some(key) if !key.is_empty() => said.replace(key, "[key]"),
            _ => said.to_owned(),
        }
    }

    /// Keeps the connection of an answer that was read to its end.
    pub fn keep(&self, reply: Reply) {
        let mut idle = self.idle.lock().unwrap_or_else(PoisonError::into_inner);
        if idle.len() < MOST_IDLE && !reply.sender.is_closed() {
            idle.push((Instant::now(), reply.sender));
        }
    }

    async fn connect(&self) -> Result<SendRequest<Full<Bytes>>, Trouble> {
        let found = timeout(self.connect, lookup_host((self.host.as_str(), self.port))).await;
        let found: Vec<_> = match found {
            Ok(Ok(found)) => found.collect(),
            _ => Vec::new(),
        };
        if self.is_remote && !are_private(&found) {
            return Err(Trouble::Elsewhere);
        }
        // These and no others: a name may lead elsewhere a moment later.
        let mut reached = None;
        for address in found {
            if let Ok(Ok(stream)) = timeout(self.connect, TcpStream::connect(address)).await {
                reached = Some(stream);
                break;
            }
        }
        let stream = reached.ok_or(Trouble::Unreached)?;
        let _ = stream.set_nodelay(true);
        let Some(trust) = &self.trust else {
            return begin(stream).await;
        };
        let connector = trust.connector().map_err(|_| Trouble::Untrusted)?;
        let name = ServerName::try_from(self.host.clone()).map_err(|_| Trouble::Lost)?;
        let stream = timeout(self.connect, connector.connect(name, stream)).await;
        begin(stream.ok().and_then(Result::ok).ok_or(Trouble::Unreached)?).await
    }
}

/// Whether each address a host has is on this PC or a private network. One without any has none.
fn are_private(found: &[SocketAddr]) -> bool {
    !found.is_empty() && found.iter().all(|address| is_private(address.ip()))
}

async fn begin<S>(stream: S) -> Result<SendRequest<Full<Bytes>>, Trouble>
where
    S: AsyncRead + AsyncWrite + Send + Unpin + 'static,
{
    let made = http1::handshake(TokioIo::new(stream)).await;
    let (sender, connection) = made.map_err(|_| Trouble::Unreached)?;
    tokio::spawn(async move {
        let _ = connection.await; // whoever reads the answer hears of an error
    });
    Ok(sender)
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

    /// The rest of the body, of which no more than `most` bytes are read, and whether that is all.
    pub async fn up_to(&mut self, most: usize) -> Result<(Vec<u8>, bool), Trouble> {
        let mut whole = Vec::new();
        while let Some(piece) = self.piece().await? {
            let room = most - whole.len();
            whole.extend_from_slice(&piece[..piece.len().min(room)]);
            if piece.len() > room {
                return Ok((whole, false));
            }
        }
        Ok((whole, true))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn model(address: &str) -> anyhow::Result<Model> {
        Model::try_from(Told {
            address: address.to_owned(),
            key: "k".to_owned(),
            patience_s: 5.0,
            connect_s: 2.0,
            is_remote: true,
            certificates: PathBuf::new(),
        })
    }

    #[test]
    fn an_address_is_read_as_the_settings_may_write_it() {
        for (address, host, port, at, base, is_secret) in [
            (
                "http://127.0.0.1:8080/v1",
                "127.0.0.1",
                8080,
                "127.0.0.1:8080",
                "/v1",
                false,
            ),
            ("http://localhost", "localhost", 80, "localhost", "", false),
            (
                "https://model.home.test/v1/",
                "model.home.test",
                443,
                "model.home.test",
                "/v1",
                true,
            ),
            (
                "https://[::1]:8443/a/b",
                "::1",
                8443,
                "[::1]:8443",
                "/a/b",
                true,
            ),
        ] {
            let model = model(address).unwrap();
            let read = (
                model.host.as_str(),
                model.port,
                model.at.as_str(),
                model.base.as_str(),
            );
            assert_eq!(read, (host, port, at, base));
            assert_eq!(model.trust.is_some(), is_secret);
        }
        assert!(model("ftp://127.0.0.1/").is_err());
        assert!(model("/v1").is_err());
    }

    #[test]
    fn what_the_server_says_never_holds_the_key() {
        let mut told = model("http://127.0.0.1/v1").unwrap();
        told.key = "Bearer s3cret-key".to_owned();
        let said = told.without_key("no user has s3cret-key, not \"Bearer s3cret-key\"");
        assert_eq!(said, "no user has [key], not \"Bearer [key]\"");
        told.key = "Bearer ".to_owned();
        assert_eq!(told.without_key("no key"), "no key");
    }

    #[test]
    fn a_name_counts_as_private_only_when_every_address_of_it_is() {
        let found = |all: &[&str]| -> Vec<SocketAddr> {
            let all = all.iter().map(|address| address.parse().unwrap());
            all.map(|address| SocketAddr::new(address, 443)).collect()
        };
        assert!(are_private(&found(&[
            "10.0.0.1",
            "::1",
            "127.0.0.1",
            "100.64.0.1"
        ])));
        for all in [
            &["10.0.0.1", "192.0.2.1"][..],
            &["::ffff:192.0.2.1"],
            &["169.254.1.1"],
            &[],
        ] {
            assert!(!are_private(&found(all)), "{all:?}");
        }
    }
}
