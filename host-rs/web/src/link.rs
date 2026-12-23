//! The private socket to the Python server, a pair neither end has a name for.
//!
//! Each message is one packet. The first comes from the Python server: JSON (`Hello`), with the
//! sockets to serve. This program says it is ready, then sends a packet with one socket and an ID for
//! each request the Python server is to answer, or a question with a number. The answer is that
//! number, a space and JSON. Some questions come with a socket instead (`Link::hold`, `follow`, `talk`),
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
use bytes::{Bytes, BytesMut};
use jarvis_model::server;
use rustix::net::{
    RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, SendAncillaryBuffer,
    SendAncillaryMessage, SendFlags, recvmsg, sendmsg,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _, Interest},
    net::UnixStream,
    runtime::Handle,
    sync::{oneshot, watch},
    time::timeout,
};

use crate::{
    api::{Checked, Settled, gateway::research, sites, spotify},
    shown::Told,
    store::{settings::Choices, usage::Limits},
    words::Written,
};

/// Both ends must speak the same one: raise it in `contracts/doctor.json`, too.
pub const PROTOCOL: u32 = 19;
const READY: &[u8] = b"ready";
const REQUEST: &[u8] = b"request";
/// The Python server bounds each of its own waits well below this.
const LONGEST_ANSWER: Duration = Duration::from_secs(30);
/// For Python to load all it needs.
const LONGEST_START: Duration = Duration::from_secs(90);
const RELEASE: Duration = Duration::from_secs(1);
const LARGEST_PACKET: usize = 256 * 1024;
/// What is read of a talk at once.
const PIECE: usize = 64 * 1024;
/// `MAX_LINE` and `MAX_BYTES` in `speechproc/wire.py`: what one answer of a talk may have.
const LONGEST_LINE: usize = 128 * 1024;
const MOST_BYTES: usize = 1024 * 1024;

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
    /// Without it the Python server answers everything about accounts.
    pub accounts: Option<Accounts>,
}

/// Where the accounts are kept and how they sign in.
#[derive(Deserialize)]
pub struct Accounts {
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
    /// How names sound, as phonemes.
    Sounds { names: &'a [String] },
    /// Restores a chat's transcript for its next request, which the log tells of `request`.
    Thaw {
        request: &'a str,
        profile: &'a str,
        session: &'a str,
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
    /// Whether a wake word can be listened for, and how the client finds speech.
    WakeInfo,
    /// Why nothing can be spoken here, or nothing.
    Voice,
    /// Whether there is speech here and works now, and whether the model takes pictures. `hears` asks
    /// for the word of a speech server, too.
    Speech { hears: bool },
    /// The model that finds speech, asked with a socket as all but the last below are (`Link::talk`).
    VadModel { request: &'a str, profile: &'a str },
    /// A text spoken in the voice the account chose.
    Speak {
        request: &'a str,
        profile: &'a str,
        text: &'a str,
        opus: bool,
    },
    /// The words of a recording, which comes over the talk and is kept until its request is sent.
    Hear { request: &'a str, profile: &'a str },
    /// A few words in one of the owner's own voices.
    Sample {
        request: &'a str,
        profile: &'a str,
        voice: &'a str,
    },
    /// A saved reply read aloud, whose text comes over the talk.
    Reply {
        request: &'a str,
        profile: &'a str,
        /// The transcript of its chat, beside which the recording is kept.
        session: &'a str,
        /// It comes as the page's events, and not as one recording.
        streams: bool,
        opus: bool,
    },
    /// The one dictation of an account.
    Dictation {
        request: &'a str,
        profile: &'a str,
        /// It is over when its speaker stops.
        ends_by_itself: bool,
        /// The recording is kept until its request is sent.
        keeps: bool,
    },
    /// What listens for the wake word for an account.
    WakeEar { request: &'a str, profile: &'a str },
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

/// A talk with the Python server about sound, or with `jarvis-reader`, in the format of the speech process: lines
/// of JSON, each with raw bytes (`speechproc/wire.py`). Dropped, it ends there too.
pub struct Talk {
    socket: UnixStream,
    read: BytesMut,
}

impl Talk {
    pub fn new(socket: StdUnixStream) -> io::Result<Self> {
        socket.set_nonblocking(true)?;
        Ok(Self {
            socket: UnixStream::from_std(socket)?,
            read: BytesMut::new(),
        })
    }

    /// Both ends of one.
    #[cfg(test)]
    pub fn pair() -> (Self, Self) {
        let (one, other) = StdUnixStream::pair().unwrap();
        (Self::new(one).unwrap(), Self::new(other).unwrap())
    }

    /// Sends all of `whole`, and that this is all.
    pub async fn give(&mut self, whole: &[u8]) -> anyhow::Result<()> {
        for piece in whole.chunks(PIECE) {
            self.say(json!({}), piece).await?;
        }
        self.say(json!({"end": true}), &[]).await
    }

    pub async fn say(&mut self, mut words: Value, sound: &[u8]) -> anyhow::Result<()> {
        if !sound.is_empty() {
            words["bytes"] = sound.len().into();
        }
        self.socket
            .write_all(format!("{words}\n").as_bytes())
            .await?;
        Ok(self.socket.write_all(sound).await?)
    }

    /// The next answer, for as long as it takes, with its bytes. Whoever stops waiting loses none of it.
    pub async fn answer(&mut self) -> anyhow::Result<(Value, Bytes)> {
        let mut seen = 0;
        let end = loop {
            if let Some(end) = self.read[seen..].iter().position(|byte| *byte == b'\n') {
                break seen + end + 1;
            }
            seen = self.read.len();
            anyhow::ensure!(seen < LONGEST_LINE, "a line that is too long");
            self.more().await?;
        };
        let words: Value = serde_json::from_slice(&self.read[..end])?;
        let size = words.get("bytes").and_then(Value::as_u64).unwrap_or(0);
        let size = usize::try_from(size)?;
        anyhow::ensure!(size <= MOST_BYTES, "more bytes than one answer has");
        while self.read.len() < end + size {
            self.more().await?;
        }
        let _ = self.read.split_to(end);
        Ok((words, self.read.split_to(size).freeze()))
    }

    async fn more(&mut self) -> anyhow::Result<()> {
        self.read.reserve(PIECE);
        let read = self.socket.read_buf(&mut self.read).await?;
        anyhow::ensure!(read > 0, "the other side ended the talk");
        Ok(())
    }

    /// Ends it, and waits a moment until the Python server has let go of what was kept for it.
    pub async fn over(mut self) {
        if self.socket.shutdown().await.is_ok() {
            let _ = timeout(RELEASE, self.socket.read(&mut [0])).await;
        }
    }
}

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

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn an_answer_has_an_end() {
        let bytes = |size: usize| format!("{{\"bytes\":{size}}}\n").into_bytes();
        let whole = [bytes(MOST_BYTES), vec![b'a'; MOST_BYTES]].concat();
        for (said, is_heard) in [
            (whole, true),
            (bytes(MOST_BYTES + 1), false),
            (vec![b' '; LONGEST_LINE + PIECE], false),
        ] {
            let (mut ours, mut theirs) = Talk::pair();
            let says = tokio::spawn(async move {
                let _ = theirs.socket.write_all(&said).await;
                theirs // still open: only its size ends the wait
            });
            let heard = timeout(Duration::from_secs(5), ours.answer()).await;
            assert_eq!(heard.expect("it is no wait").is_ok(), is_heard);
            drop(ours);
            says.await.unwrap();
        }
    }
}
