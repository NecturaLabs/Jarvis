//! The private socket to the Python server, a pair neither end has a name for.
//!
//! Each message is one packet. The first comes from the Python server: JSON (`Hello`), with the
//! sockets to serve. This program says it is ready, then sends questions with a number. The answer is
//! that number, a space and JSON. A packet with one socket and an ID is a whole request, which only
//! `api::Halt::HandOn` still gives away. Some questions come with a socket instead (`Link::hold`, `follow`, `talk`),
//! and so does each that the Python server asks (`runs::asked`).
//! When either end goes, the other reads the end of the socket.

use std::{
    collections::HashMap,
    io::{self, IoSlice, IoSliceMut, Read as _},
    mem::MaybeUninit,
    net::Shutdown,
    os::fd::{AsFd, OwnedFd},
    os::unix::net::UnixStream as StdUnixStream,
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicU64, Ordering},
    },
    time::Duration,
};

use anyhow::Context as _;
use bytes::Bytes;
use jarvis_model::server;
use rustix::net::{
    RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, SendAncillaryBuffer,
    SendAncillaryMessage, SendFlags, recvmsg, sendmsg,
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio::{
    io::Interest,
    net::UnixStream,
    runtime::Handle,
    sync::{oneshot, watch},
    time::timeout,
};

pub use jarvis_speech::Talk;

use crate::{
    api::{Checked, Settled, gateway::research, sites, spotify},
    shown::Told,
    speech,
    store::{settings::Choices, usage::Limits},
    words::Written,
};

/// Both ends must speak the same one: raise it in `contracts/doctor.json`, too.
pub const PROTOCOL: u32 = 22;
const READY: &[u8] = b"ready";
const REQUEST: &[u8] = b"request";
/// The Python server bounds each of its own waits well below this.
const LONGEST_ANSWER: Duration = Duration::from_secs(30);
/// For Python to load all it needs.
const LONGEST_START: Duration = Duration::from_secs(90);
const LARGEST_PACKET: usize = 256 * 1024;

/// What the Python server says once, before anything else.
#[derive(Deserialize)]
pub struct Hello {
    /// The `Host` values the site answers to, each with the origin it belongs to.
    pub hosts: Vec<(String, String)>,
    /// The origin of the page when it is hosted apart, else "".
    pub page: String,
    pub content_security_policy: String,
    pub permissions_policy: String,
    /// Each address of a file of the page, with the file and its type.
    pub assets: HashMap<String, (PathBuf, String)>,
    /// The most connections at once over plain HTTP.
    pub connections: usize,
    /// The most bytes a request that only Python answers may send over HTTP/2 or HTTP/3.
    pub largest_body: usize,
    pub tls: Option<Certificate>,
    /// The least severe lines to log, as Python logs.
    pub log_level: String,
    /// Always told. `Door` takes it.
    pub accounts: Option<Accounts>,
}

/// Where the accounts are kept and how they sign in.
#[derive(Deserialize)]
pub struct Accounts {
    /// Nobody signs in, and only this PC reaches the site (`--local`).
    pub local: bool,
    /// The folder with one of its own for each account.
    pub profiles: PathBuf,
    pub access: PathBuf,
    pub consent: PathBuf,
    pub devices: PathBuf,
    pub usage: PathBuf,
    pub artifacts: PathBuf,
    /// How many requests may use the model at once.
    pub slots: usize,
    pub sites: sites::Told,
    /// Is there while the site serves its owners alone.
    pub maintenance: PathBuf,
    /// The terms of use in force, by their date.
    pub terms: String,
    /// What is masked of the steps and replies that are shown.
    pub shown: Told,
    pub limits: Limits,
    pub settings: Choices,
    /// What an account sets on its profile.
    pub profile: Settled,
    /// What the page may ask about the services.
    pub diagnostics: Checked,
    pub patterns: Written,
    pub discord: Option<Provider>,
    pub google: Option<Provider>,
    /// Where pictures of Discord accounts come from.
    pub discord_pictures: String,
    /// The names Google gives itself in what it signs.
    pub google_issuers: Vec<String>,
    /// Where pictures of Google accounts come from.
    pub google_pictures: String,
    /// The certificate authorities Python trusts.
    pub certificates: PathBuf,
    /// What the providers are told is asking.
    pub user_agent: String,
    /// The model server. Without it the Python server asks it.
    pub model: Option<server::Told>,
    /// What the owner set for the look-ups of computers.
    pub research: research::Told,
    /// Without it nobody can link Spotify.
    pub spotify: Option<spotify::Told>,
    /// The owner's setting leaves Spotify to the Python server.
    pub spotify_in_python: bool,
    /// Without it nothing is spoken or heard here.
    pub speech: Option<speech::Told>,
}

/// A provider people sign in with. It has no `Debug`, which would show the secret.
#[derive(Deserialize)]
pub struct Provider {
    pub client_id: String,
    pub client_secret: String,
    pub authorization_url: String,
    pub scope: String,
    pub callback: String,
    pub cookie: String,
    pub exchange_url: String,
    pub user_url: String,
    /// Whether this program asks the provider who someone is. If not, the Python server does.
    pub exchange: bool,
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

type Answer = oneshot::Sender<Bytes>;

/// A question for the Python server, about what only its memory holds.
#[derive(Serialize)]
#[serde(tag = "what", rename_all = "snake_case")]
pub enum Question<'a> {
    /// What `/api/status` says.
    Status,
    /// What the service can do, and for whom accepted the terms. `opens` asks for the assistant's name,
    /// too.
    Abilities {
        profile: Option<&'a str>,
        opens: bool,
    },
    /// Whether accounts have workspaces. The model server is not asked for that.
    Workspaces,
    /// Where an account's workspace is, and how much is in it when that `counts`.
    Workspace { profile: &'a str, counts: bool },
    /// The model's name, and its own word for a thinking effort.
    Model {
        effort: Option<&'a str>,
        /// The computer's look-ups are judged by these words of its user (ADR 0079). A question of the
        /// judge has no computer: nobody said anything new.
        computer: Option<&'a str>,
        words: &'a str,
    },
    /// A place for a large download of an account, asked with a socket, which `Link::hold` explains.
    LargeDownload { profile: &'a str },
    /// A piece of a request's work: asked with a socket, which `runs::turn` explains.
    Work,
    /// A reply that is spoken while it is written: its text comes over the talk (`Link::talk`), then the
    /// Python server sends each piece as it `streams`, or only says when that is over.
    Spoken {
        profile: &'a str,
        session: &'a str,
        streams: bool,
    },
}

#[derive(Serialize)]
struct Asked<'a> {
    ask: u64,
    #[serde(flatten)]
    question: Question<'a>,
}

/// Who waits for the public status: one question is under way for all who came before it.
#[derive(Default)]
struct Round {
    under_way: bool,
    next: Vec<Answer>,
}

/// What the Python server keeps for this program until this is dropped: a place for a large download.
pub struct Held(StdUnixStream);

impl Drop for Held {
    fn drop(&mut self) {
        // The next request may come at once, so this waits until the Python server let go.
        if self.0.shutdown(Shutdown::Write).is_ok() {
            let _ = self.0.read(&mut [0]);
        }
    }
}

/// A question of the Python server, and the socket it is answered on.
pub type FromPython = (Bytes, UnixStream);

pub struct Link {
    /// Any connected Unix socket fits the type: this one keeps packets apart.
    socket: UnixStream,
    numbers: AtomicU64,
    /// The questions without an answer yet, by their number.
    open: Mutex<HashMap<u64, Answer>>,
    status: Mutex<Round>,
    /// The Python server is gone, or a packet of its could not be read.
    is_over: watch::Sender<bool>,
}

impl Link {
    /// Starts the Python server behind this one, with a socket as its standard input.
    pub fn before(command: &mut Command) -> anyhow::Result<(Self, Child)> {
        use rustix::net::{AddressFamily, SocketFlags, SocketType, socketpair};
        let kind = SocketType::SEQPACKET;
        let (ours, theirs) = socketpair(AddressFamily::UNIX, kind, SocketFlags::CLOEXEC, None)?;
        let child = command.stdin(Stdio::from(theirs)).spawn();
        let child = child.context("its Python part could not be started")?;
        // The command keeps its copy of the other end, which would hide that the child is gone.
        command.stdin(Stdio::null());
        let ours = StdUnixStream::from(ours);
        ours.set_nonblocking(true)?;
        Ok((Self::over(UnixStream::from_std(ours)?), child))
    }

    /// Waits until the Python server behind this one can answer.
    pub async fn begins(&self) -> anyhow::Result<()> {
        let (said, _) = timeout(LONGEST_START, self.receive()).await??;
        let spoken: Spoken = serde_json::from_slice(&said)?;
        anyhow::ensure!(spoken.protocol == PROTOCOL, "another protocol");
        Ok(())
    }

    /// Takes the socket given as standard input, and what the Python server says first.
    pub async fn open(stdin: impl AsFd) -> anyhow::Result<(Self, Hello, Vec<OwnedFd>)> {
        let socket = stdin.as_fd().try_clone_to_owned()?;
        rustix::net::sockopt::socket_type(&socket)
            .ok()
            .filter(|kind| *kind == rustix::net::SocketType::SEQPACKET)
            .context("jarvisctl starts this program, with a socket to it")?;
        let socket = StdUnixStream::from(socket);
        socket.set_nonblocking(true)?;
        let link = Self::over(UnixStream::from_std(socket)?);
        let (said, sockets) = link.receive().await?;
        let spoken: Spoken = serde_json::from_slice(&said).context("unreadable first message")?;
        anyhow::ensure!(
            spoken.protocol == PROTOCOL,
            "Jarvis speaks another protocol, so build this program again"
        );
        let hello = serde_json::from_slice(&said).context("unreadable first message")?;
        Ok((link, hello, sockets))
    }

    fn over(socket: UnixStream) -> Self {
        Self {
            socket,
            numbers: AtomicU64::new(1),
            open: Mutex::default(),
            status: Mutex::default(),
            is_over: watch::channel(false).0,
        }
    }

    /// A pair of ends, for a test in the place of the Python server.
    #[cfg(test)]
    pub fn pair() -> (Self, Self) {
        use rustix::net::{AddressFamily, SocketFlags, SocketType, socketpair};
        let flags = SocketFlags::CLOEXEC | SocketFlags::NONBLOCK;
        let ends = socketpair(AddressFamily::UNIX, SocketType::SEQPACKET, flags, None).unwrap();
        let end = |end| Self::over(UnixStream::from_std(StdUnixStream::from(end)).unwrap());
        (end(ends.0), end(ends.1))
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

    /// The answer to a question as JSON, or `None` when the Python server could not tell it.
    pub async fn ask(&self, question: Question<'_>) -> Option<Bytes> {
        let ask = self.numbers.fetch_add(1, Ordering::Relaxed);
        let words = serde_json::to_vec(&Asked { ask, question }).ok()?;
        let (answer, answered) = oneshot::channel();
        lock(&self.open).insert(ask, answer);
        let answer = match self.send(&words, None).await {
            Ok(()) => timeout(LONGEST_ANSWER, answered).await,
            Err(_) => {
                lock(&self.open).remove(&ask);
                return None;
            }
        };
        lock(&self.open).remove(&ask); // it is still there when no answer came
        answer.ok()?.ok().filter(|answer| answer != "null")
    }

    /// Asks for what is held until it is given back. The answer comes on a socket that both ends keep
    /// meanwhile, so that it is free again however this program ends. Called on a thread that may wait.
    pub fn hold(&self, question: Question<'_>) -> anyhow::Result<(Value, Held)> {
        let (ours, theirs) = StdUnixStream::pair()?;
        ours.set_read_timeout(Some(LONGEST_ANSWER))?;
        let words = serde_json::to_vec(&Asked { ask: 0, question })?;
        Handle::current().block_on(self.send(&words, Some(&theirs)))?;
        drop(theirs);
        let mut held = Held(ours);
        let mut said = Vec::new();
        // The answer ends in a line feed.
        while said.last() != Some(&b'\n') {
            let mut piece = [0; 4096];
            let read = held.0.read(&mut piece)?;
            anyhow::ensure!(read > 0, "no answer from the Python server");
            said.extend_from_slice(&piece[..read]);
        }
        Ok((serde_json::from_slice(&said)?, held))
    }

    /// Asks a question that is answered on a socket of its own, for as long as either end keeps it.
    pub async fn follow(&self, question: Question<'_>) -> io::Result<UnixStream> {
        let (ours, theirs) = StdUnixStream::pair()?;
        ours.set_nonblocking(true)?;
        let words = serde_json::to_vec(&Asked { ask: 0, question })?;
        self.send(&words, Some(&theirs)).await?;
        UnixStream::from_std(ours)
    }

    /// Ends the socket, from which the Python server knows that it is to end.
    pub fn close(&self) {
        let _ = rustix::net::shutdown(&self.socket, rustix::net::Shutdown::Both);
    }

    /// Waits until the Python server is gone.
    pub async fn ended(&self) {
        let _ = self.is_over.subscribe().wait_for(|is_over| *is_over).await;
    }

    /// Begins a talk.
    pub async fn talk(&self, question: Question<'_>) -> anyhow::Result<Talk> {
        let (ours, theirs) = StdUnixStream::pair()?;
        let words = serde_json::to_vec(&Asked { ask: 0, question })?;
        self.send(&words, Some(&theirs)).await?;
        Ok(Talk::new(ours)?)
    }

    /// The public status as JSON, or `None` when the Python server could not tell it.
    ///
    /// Callers that ask while an answer is on its way share the next one, so many of them keep
    /// the Python server no busier than one, and none hears of a time before it asked.
    pub async fn status(self: &Arc<Self>) -> Option<Bytes> {
        let (answer, status) = oneshot::channel();
        let first = {
            let mut round = lock(&self.status);
            round.next.push(answer);
            !std::mem::replace(&mut round.under_way, true)
        };
        if first {
            // On its own, so that it goes on for the others when this client leaves.
            tokio::spawn(Arc::clone(self).tell_status());
        }
        status.await.ok()
    }

    async fn tell_status(self: Arc<Self>) {
        loop {
            let waiting = {
                let mut round = lock(&self.status);
                if round.next.is_empty() {
                    round.under_way = false;
                    return;
                }
                std::mem::take(&mut round.next)
            };
            // Without an answer they are dropped, which each of them hears.
            if let Some(status) = self.ask(Question::Status).await {
                for answer in waiting {
                    let _ = answer.send(status.clone()); // one may have left
                }
            }
        }
    }

    /// Hands each answer to who asked, and each question of the Python server to `asked`, until that is
    /// gone.
    pub async fn listen(&self, mut asked: impl FnMut(FromPython)) {
        while let Ok((mut said, mut sockets)) = self.receive().await {
            if let Some(socket) = sockets.pop() {
                let socket = StdUnixStream::from(socket);
                let socket = socket.set_nonblocking(true).map(|()| socket);
                if let Ok(socket) = socket.and_then(UnixStream::from_std) {
                    asked((said, socket));
                }
                continue;
            }
            let Some(space) = said.iter().position(|byte| *byte == b' ') else {
                continue;
            };
            let number = said.split_to(space);
            let number = std::str::from_utf8(&number)
                .ok()
                .and_then(|n| n.parse().ok());
            if let Some(answer) = number.and_then(|number| lock(&self.open).remove(&number)) {
                let _ = answer.send(said.slice(1..)); // who asked may have left
            }
        }
        self.is_over.send_replace(true);
        lock(&self.open).clear();
    }

    async fn send(&self, words: &[u8], socket: Option<&StdUnixStream>) -> io::Result<()> {
        send(&self.socket, words, socket).await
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

/// Sends one packet, with a socket beside it.
pub async fn send(to: &UnixStream, words: &[u8], socket: Option<&StdUnixStream>) -> io::Result<()> {
    to.async_io(Interest::WRITABLE, || {
        let mut room = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
        let mut beside = SendAncillaryBuffer::new(&mut room);
        let sockets = socket.map(|socket| [socket.as_fd()]);
        if let Some(sockets) = &sockets {
            beside.push(SendAncillaryMessage::ScmRights(sockets));
        }
        let flags = SendFlags::DONTWAIT | SendFlags::NOSIGNAL;
        sendmsg(to, &[IoSlice::new(words)], &mut beside, flags)?;
        Ok(())
    })
    .await
}

fn lock<T>(kept: &Mutex<T>) -> MutexGuard<'_, T> {
    kept.lock().unwrap_or_else(PoisonError::into_inner)
}
