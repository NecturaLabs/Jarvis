//! The private socket to the Python server, a pair neither end has a name for.
//!
//! Each message is one packet. The first comes from the Python server: JSON (`Hello`), with the
//! sockets to serve. This program says it is ready, then sends a packet with one socket and an ID for
//! each request the Python server is to answer, or asks for the public status. When either end goes,
//! the other reads the end of the socket.

use std::{
    collections::HashMap,
    io::{self, IoSlice, IoSliceMut},
    mem::MaybeUninit,
    os::fd::{AsFd, OwnedFd},
    os::unix::net::UnixStream as StdUnixStream,
    path::PathBuf,
};

use anyhow::Context as _;
use bytes::Bytes;
use rustix::net::{
    RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, SendAncillaryBuffer,
    SendAncillaryMessage, SendFlags, recvmsg, sendmsg,
};
use serde::Deserialize;
use tokio::{
    io::Interest,
    net::UnixStream,
    sync::{Mutex, mpsc, oneshot},
};

/// Both ends must speak the same one: raise it with `PROTOCOL` in `webchat/front.py`.
pub const PROTOCOL: u32 = 1;
const READY: &[u8] = b"ready";
const REQUEST: &[u8] = b"request";
const STATUS: &[u8] = b"status";
const LARGEST_PACKET: usize = 256 * 1024;

/// What the Python server says once, before anything else.
#[derive(Deserialize)]
pub struct Hello {
    /// The `Host` values the site answers to, and whether each is reached over HTTPS.
    pub hosts: Vec<(String, bool)>,
    /// The origin of the page when it is hosted apart, else "".
    pub page: String,
    pub content_security_policy: String,
    pub permissions_policy: String,
    /// Each address of a file of the page, with the file and its type.
    pub assets: HashMap<String, (PathBuf, String)>,
    /// The most connections at once over plain HTTP.
    pub connections: usize,
    /// The most bytes a request may send over HTTP/2 or HTTP/3.
    pub largest_body: usize,
    pub tls: Option<Certificate>,
    /// The least severe lines to log, as Python logs.
    pub log_level: String,
}

#[derive(Deserialize)]
pub struct Certificate {
    pub chain: PathBuf,
    pub key: PathBuf,
    /// The `Alt-Svc` value that tells a browser of HTTP/3.
    pub alt_svc: String,
}

#[derive(Deserialize)]
struct Spoken {
    protocol: u32,
}

type Ask = oneshot::Sender<Bytes>;

pub struct Link {
    /// Any connected Unix socket fits the type: this one keeps packets apart.
    socket: UnixStream,
    ask: mpsc::Sender<Ask>,
    asked: Mutex<mpsc::Receiver<Ask>>,
}

impl Link {
    /// Takes the socket given as standard input, and what the Python server says first.
    pub async fn open(stdin: impl AsFd) -> anyhow::Result<(Self, Hello, Vec<OwnedFd>)> {
        let socket = stdin.as_fd().try_clone_to_owned()?;
        rustix::net::sockopt::socket_type(&socket)
            .ok()
            .filter(|kind| *kind == rustix::net::SocketType::SEQPACKET)
            .context("`jarvisctl webchat` starts this program, with a socket to it")?;
        let socket = StdUnixStream::from(socket);
        socket.set_nonblocking(true)?;
        let (ask, asked) = mpsc::channel(64);
        let link = Self {
            socket: UnixStream::from_std(socket)?,
            ask,
            asked: Mutex::new(asked),
        };
        let (said, sockets) = link.receive().await?;
        let spoken: Spoken = serde_json::from_slice(&said).context("unreadable first message")?;
        anyhow::ensure!(
            spoken.protocol == PROTOCOL,
            "this program speaks protocol {PROTOCOL} and Jarvis {}: build it again",
            spoken.protocol
        );
        let hello = serde_json::from_slice(&said).context("unreadable first message")?;
        Ok((link, hello, sockets))
    }

    pub async fn ready(&self) -> io::Result<()> {
        self.send(READY, None).await
    }

    /// Gives the Python server one end of a new socket, as if a client had connected to it, and the
    /// ID the request has in the logs.
    pub async fn hand_on(&self, id: &str) -> io::Result<UnixStream> {
        let (ours, theirs) = StdUnixStream::pair()?;
        ours.set_nonblocking(true)?;
        self.send(&[REQUEST, b" ", id.as_bytes()].concat(), Some(&theirs))
            .await?;
        UnixStream::from_std(ours)
    }

    /// The public status as JSON, or `None` when the Python server could not tell it.
    ///
    /// Callers that ask while an answer is on its way share the next one, so many of them keep
    /// the Python server no busier than one, and none hears of a time before it asked.
    pub async fn status(&self) -> Option<Bytes> {
        let (answer, status) = oneshot::channel();
        self.ask.send(answer).await.ok()?;
        status.await.ok().filter(|status| status != "null")
    }

    /// Passes the questions and their answers on until the Python server is gone.
    pub async fn listen(&self) {
        let mut asked = self.asked.lock().await;
        let mut waiting: Vec<Ask> = Vec::new();
        loop {
            tokio::select! {
                Some(ask) = asked.recv(), if waiting.is_empty() => {
                    waiting.push(ask);
                    while let Ok(ask) = asked.try_recv() {
                        waiting.push(ask);
                    }
                    if self.send(STATUS, None).await.is_err() {
                        return;
                    }
                }
                said = self.receive() => match said {
                    Ok((status, _)) => {
                        for ask in waiting.drain(..) {
                            // One whose client left no longer listens.
                            let _ = ask.send(status.clone());
                        }
                    }
                    Err(_) => return,
                },
            }
        }
    }

    async fn send(&self, words: &[u8], socket: Option<&StdUnixStream>) -> io::Result<()> {
        self.socket
            .async_io(Interest::WRITABLE, || {
                let mut room = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
                let mut beside = SendAncillaryBuffer::new(&mut room);
                let sockets = socket.map(|socket| [socket.as_fd()]);
                if let Some(sockets) = &sockets {
                    beside.push(SendAncillaryMessage::ScmRights(sockets));
                }
                let flags = SendFlags::DONTWAIT | SendFlags::NOSIGNAL;
                sendmsg(&self.socket, &[IoSlice::new(words)], &mut beside, flags)?;
                Ok(())
            })
            .await
    }

    async fn receive(&self) -> io::Result<(Bytes, Vec<OwnedFd>)> {
        self.socket
            .async_io(Interest::READABLE, || {
                let mut said = vec![0; LARGEST_PACKET];
                let mut room = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(2))];
                let mut beside = RecvAncillaryBuffer::new(&mut room);
                let flags = RecvFlags::DONTWAIT | RecvFlags::CMSG_CLOEXEC;
                let packet = recvmsg(
                    &self.socket,
                    &mut [IoSliceMut::new(&mut said)],
                    &mut beside,
                    flags,
                )?;
                if packet.bytes == 0 {
                    return Err(io::ErrorKind::UnexpectedEof.into());
                }
                said.truncate(packet.bytes);
                let sockets = beside
                    .drain()
                    .filter_map(|message| match message {
                        RecvAncillaryMessage::ScmRights(sockets) => Some(sockets),
                        _ => None,
                    })
                    .flatten()
                    .collect();
                Ok((said.into(), sockets))
            })
            .await
    }
}
