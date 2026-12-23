//! The terminal client's own WebSocket: many model calls on one connection (ADR 0064).
//!
//! Each is let in, waits, is answered and counted as one over HTTP is (`calls`). A socket has one
//! call at a time.

use std::{
    collections::{BTreeMap, HashMap},
    sync::{
        Arc, Mutex, PoisonError,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use bytes::{Bytes, BytesMut};
use flate2::{Decompress, FlushDecompress, Status};
use jarvis_contracts::{Json, LIMITS};
use serde_json::{json, value::RawValue};
use tokio::{
    io::{AsyncRead, AsyncWrite},
    sync::Semaphore,
    task::{spawn_blocking, yield_now},
    time::{Instant, timeout},
};

use super::{
    COMPLETIONS, LARGEST_CALL, TEXTS,
    calls::{Call, Caller, Exchange, Line, no_call},
};
use crate::{
    api::{
        Api, Content, Halt, LARGEST_BODY, Said,
        known::Known,
        room::{Place, Room},
    },
    door::Wanted,
    socket::{Gone, NO_TEXT, NORMAL, Piece, Socket},
    told,
};

const OWN: Json = LIMITS.at("chat_socket");
/// The header in which a client says what it can do beyond the first version.
pub const HEADER: &str = "x-jarvis-capabilities";
const LONGEST_HEADER: usize = OWN.at("capabilities_characters").whole();
const ABILITIES: [&str; 2] = OWN.at("capabilities").list();
const MOST: usize = OWN.at("in_all").whole();
const MOST_OF_ONE: usize = OWN.at("an_account").whole();
const IDLE: Duration = Duration::from_secs(OWN.at("idle_s").whole() as u64);
const LIFE: Duration = Duration::from_secs(OWN.at("life_s").whole() as u64);
/// A call and what is around it.
const LARGEST: usize = LARGEST_CALL + OWN.at("around_a_call").whole();
const LAST_ID: usize = LIMITS.at("model_call").at("last_id").whole();
/// The longest message that may cancel a call.
const LONGEST_CANCEL: usize = 4096;
/// What is read of a compressed message at a time.
const PIECE: usize = 32 * 1024;

/// What a client can do beyond the first version of the socket.
#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Abilities {
    /// It ends a call with a message instead of its connection.
    cancel: bool,
    /// It sends large messages compressed.
    zlib: bool,
}

impl Abilities {
    pub fn read(header: &str) -> Self {
        let has = |wanted: &str| {
            let mut words = header.split(',').map(str::trim);
            header.len() <= LONGEST_HEADER && words.any(|word| word.eq_ignore_ascii_case(wanted))
        };
        let [cancel, zlib] = ABILITIES.map(has);
        Self { cancel, zlib }
    }

    /// The first message of the server.
    fn ready(self) -> String {
        let has = [self.cancel, self.zlib];
        let both = ABILITIES.iter().zip(has);
        let known: Vec<_> = both.filter_map(|(name, has)| has.then_some(name)).collect();
        let mut ready = json!({"type": "ready", "version": 1});
        if !known.is_empty() {
            ready["capabilities"] = json!(known);
        }
        ready.to_string()
    }
}

/// The accounts with a chat socket, and how many each has.
#[derive(Default)]
pub struct Open(Mutex<HashMap<String, usize>>);

/// One of them, until this is dropped.
struct Seat {
    open: Arc<Open>,
    account: String,
}

impl Open {
    fn enter(self: &Arc<Self>, account: &str) -> Option<Seat> {
        let mut open = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        let own = open.get(account).copied().unwrap_or_default();
        if own >= MOST_OF_ONE || open.values().sum::<usize>() >= MOST {
            return None;
        }
        open.insert(account.to_owned(), own + 1);
        Some(Seat {
            open: Arc::clone(self),
            account: account.to_owned(),
        })
    }
}

impl Drop for Seat {
    fn drop(&mut self) {
        let mut open = self.open.0.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(own) = open.get_mut(&self.account) {
            *own -= 1;
            if *own == 0 {
                open.remove(&self.account);
            }
        }
    }
}

/// A chat socket that is let in.
pub struct Chat {
    api: Arc<Api>,
    bearer: String,
    request: String,
    abilities: Abilities,
    is_owner: bool,
    seat: Seat,
    /// Whether the log tells of a message that was no call: one line, however many there are.
    told_of_no_call: AtomicBool,
}

/// Why no more is read from a client.
#[derive(Debug, PartialEq)]
enum Stop {
    Gone,
    /// It is told this first.
    Because(&'static str),
    /// It sent a text that is none.
    NoText,
}

impl From<Gone> for Stop {
    fn from(_: Gone) -> Self {
        Self::Gone
    }
}

impl Api {
    /// Lets a computer have a chat socket, or says why not, or leaves it to the Python server. With
    /// the account.
    pub async fn open_chat(
        self: &Arc<Self>,
        wanted: &Wanted,
        request: String,
    ) -> (Result<Chat, Result<Said, Halt>>, String) {
        let Some(call) = wanted.call.as_ref().filter(|_| self.model.is_some()) else {
            return (Err(Err(Halt::HandOn)), String::new());
        };
        let (api, bearer) = (Arc::clone(self), call.bearer.clone());
        let named = request.clone();
        let known = spawn_blocking(move || {
            let known = api.known(&bearer, &named)?;
            let is_owner = match &known {
                Ok(computer) => api.access.is_owner(&computer.profile)?,
                Err(_) => false,
            };
            anyhow::Ok(known.map(|computer| (computer.profile, is_owner)))
        });
        let (account, is_owner) = match known.await {
            Ok(Ok(Ok(known))) => known,
            Ok(Ok(Err((said, account)))) => return (Err(Ok(said)), account),
            _ => return (Err(Err(Halt::HandOn)), String::new()),
        };
        let Some(seat) = self.chats_open.enter(&account) else {
            told::refused(&request, Some(&account), "gateway-call", "busy");
            let words = TEXTS.at("no_socket").words();
            let error = json!({"error": {"message": words, "type": "busy"}});
            let said = Said::json(http::StatusCode::SERVICE_UNAVAILABLE, &error);
            return (Err(Ok(said)), account);
        };
        let chat = Chat {
            api: Arc::clone(self),
            bearer: call.bearer.clone(),
            request,
            abilities: call.abilities,
            is_owner,
            seat,
            told_of_no_call: AtomicBool::new(false),
        };
        (Ok(chat), account)
    }
}

impl Chat {
    /// Answers the calls of a client until it leaves or its time is over. `requests` counts each.
    pub async fn serve<S>(self, client: Socket<S>, requests: &Semaphore)
    where
        S: AsyncRead + AsyncWrite + Unpin + Send,
    {
        let mut link = Link {
            client,
            abilities: self.abilities,
            room: Arc::clone(&self.api.room.calls),
            account: self.seat.account.clone(),
            is_owner: self.is_owner,
            request: self.request.clone(),
            heard: BytesMut::new(),
        };
        match self.converse(&mut link, requests).await {
            Stop::Because(why) => link.client.close(NORMAL, why).await,
            Stop::NoText => link.client.close(NO_TEXT, "").await,
            Stop::Gone => {}
        }
    }

    async fn converse<S>(&self, link: &mut Link<S>, requests: &Semaphore) -> Stop
    where
        S: AsyncRead + AsyncWrite + Unpin + Send,
    {
        link.client.say(&self.abilities.ready());
        let born = Instant::now();
        let (mut last, mut previous) = (born, 0);
        loop {
            let ends = (last + IDLE).min(born + LIFE);
            let message = match link.message(ends).await {
                Ok(message) => message,
                Err(Stop::Because("idle")) if ends == born + LIFE => {
                    return Stop::Because("expired");
                }
                Err(stop) => return stop,
            };
            let Ok(frame) = Known::read(&message, &["type", "id", "body"]) else {
                return Stop::Gone;
            };
            let words = |name| frame.get(name).map(RawValue::get);
            let kind = words("type").and_then(|kind| serde_json::from_str::<String>(kind).ok());
            let id = words("id").and_then(|id| id.parse::<usize>().ok());
            match (kind.as_deref(), id, frame.get("body")) {
                (Some("ping"), None, None) if !frame.more => {
                    let (api, bearer) = (Arc::clone(&self.api), self.bearer.clone());
                    let request = self.request.clone();
                    match spawn_blocking(move || api.known(&bearer, &request)).await {
                        Ok(Ok(Ok(_))) => link.client.say(r#"{"type":"pong"}"#),
                        Ok(Ok(Err(_))) => return Stop::Because("sign-in changed"),
                        _ => return Stop::Gone,
                    }
                }
                // It came too late: the call had ended.
                (Some("cancel"), Some(1..), _) if self.abilities.cancel && id <= Some(previous) => {
                }
                (Some("generate"), Some(id), Some(body))
                    if (previous + 1..=LAST_ID).contains(&id) && body.get().starts_with('{') =>
                {
                    previous = id;
                    let _under_way = requests.acquire().await;
                    let start = body.get().as_ptr().addr() - message.as_ptr().addr();
                    let body = start..start + body.get().len();
                    drop(frame);
                    let mut turn = Turn {
                        link,
                        id,
                        end: End::Awaited,
                        is_done: false,
                    };
                    if self.answer(message, body, &mut turn).await.is_none() {
                        return Stop::Gone;
                    }
                    if turn.end != End::Lost && turn.end != End::Told {
                        turn.interrupted().await;
                    }
                    if turn.end == End::Lost {
                        return Stop::Gone;
                    }
                    last = Instant::now();
                }
                _ => return Stop::Because("invalid request"),
            }
        }
    }

    /// Answers one call: `body` is where it is in `message`. `None` when nobody can tell whose it is.
    async fn answer<S>(
        &self,
        message: Bytes,
        body: std::ops::Range<usize>,
        turn: &mut Turn<'_, S>,
    ) -> Option<()>
    where
        S: AsyncRead + AsyncWrite + Unpin + Send,
    {
        let admitted = self.api.admitted(&self.bearer, &self.request).await?;
        let (caller, warned): (Caller, _) = match admitted {
            Ok(admitted) => admitted,
            Err((said, _)) => {
                turn.whole(said).await;
                return Some(());
            }
        };
        let call = Call::read(&message[body], self.api.usage.limits.reply_tokens);
        drop(message); // what goes on is a copy, and its place is free for another
        match call {
            Ok(Some(call)) => self.api.complete(&caller, &call, warned, turn).await,
            _ if self.told_of_no_call.swap(true, Ordering::Relaxed) => {
                turn.whole(super::no_call()).await;
            }
            _ => turn.whole(no_call(&caller)).await,
        }
        Some(())
    }
}

/// A client's socket, with what its messages may take.
struct Link<S> {
    client: Socket<S>,
    abilities: Abilities,
    room: Arc<Room>,
    account: String,
    is_owner: bool,
    request: String,
    /// What came of a message during a call: its start at least, when it is too long to matter.
    heard: BytesMut,
}

/// A message as far as it came.
#[derive(Default)]
struct Message {
    text: Vec<u8>,
    /// What came for it, compressed or not.
    came: usize,
    inflate: Option<Decompress>,
    is_inflated: bool,
    place: Option<Place>,
}

impl<S: AsyncRead + AsyncWrite + Unpin> Link<S> {
    /// The next whole message. One must begin before `ends`, and then come as a call over HTTP must.
    async fn message(&mut self, ends: Instant) -> Result<Bytes, Stop> {
        let mut patience = None;
        let heard = std::mem::take(&mut self.heard);
        if heard.len() > LONGEST_CANCEL {
            return Err(Stop::Gone); // the rest of it was not kept
        }
        if !heard.is_empty() {
            patience = Some(super::patience(COMPLETIONS, LARGEST));
        }
        let mut message = Message {
            came: heard.len(),
            text: heard.into(),
            ..Message::default()
        };
        loop {
            let left = match &mut patience {
                None => ends.saturating_duration_since(Instant::now()),
                Some(patience) => {
                    let most = LARGEST.saturating_sub(message.came);
                    patience.left(self.client.missing().unwrap_or(most))
                }
            };
            let piece = timeout(left, self.client.piece()).await;
            let piece = piece.map_err(|_| Stop::Because("idle"))??;
            let awaited = patience.get_or_insert_with(|| super::patience(COMPLETIONS, LARGEST));
            let longest = awaited.left(LARGEST);
            let is_last = piece.is_last;
            // Another call of the account may hold the place, for as long as that takes to come.
            let taken = timeout(longest, self.take(&mut message, piece)).await;
            taken.map_err(|_| Stop::Because("busy"))??;
            if is_last {
                if message.came == 0 {
                    message = Message::default(); // nothing was said
                    patience = None;
                    continue;
                }
                let is_squeezed = message.inflate.is_some();
                let is_text = std::str::from_utf8(&message.text).is_ok();
                if is_squeezed && !(is_text && message.is_inflated) {
                    return Err(Stop::Gone);
                }
                if !is_text {
                    return Err(Stop::NoText);
                }
                let text = Bytes::from(message.text);
                return Ok(message.place.unwrap_or_default().hold(text));
            }
        }
    }

    /// Adds a piece to a message, and makes room for what is in it.
    async fn take(&self, message: &mut Message, piece: Piece) -> Result<(), Stop> {
        message.came += piece.bytes.len();
        if message.came > LARGEST {
            return Err(Stop::Gone);
        }
        if piece.is_text {
            self.grow(message, piece.bytes.len()).await?;
            message.text.extend_from_slice(&piece.bytes);
            return Ok(());
        }
        if !self.abilities.zlib {
            return Err(Stop::Gone);
        }
        let mut inflate = message
            .inflate
            .take()
            .unwrap_or_else(|| Decompress::new(true));
        let mut rest = &piece.bytes[..];
        let mut part = vec![0; PIECE];
        while !message.is_inflated {
            let (read, written) = (inflate.total_in(), inflate.total_out());
            let status = inflate.decompress(rest, &mut part, FlushDecompress::None);
            let status = status.map_err(|_| Stop::Gone)?;
            let read = (inflate.total_in() - read) as usize;
            let written = (inflate.total_out() - written) as usize;
            rest = &rest[read..];
            if message.text.len() + written > LARGEST {
                return Err(Stop::Gone);
            }
            self.grow(message, written).await?;
            message.text.extend_from_slice(&part[..written]);
            message.is_inflated = status == Status::StreamEnd;
            if rest.is_empty() && written < part.len() {
                break; // the rest of it is still to come
            }
            if read == 0 && written == 0 {
                return Err(Stop::Gone);
            }
            yield_now().await;
        }
        message.inflate = Some(inflate);
        Ok(())
    }

    /// Makes room for `more` of a message. A small one needs none.
    async fn grow(&self, message: &mut Message, more: usize) -> Result<(), Stop> {
        let length = message.text.len();
        if length + more <= LARGEST_BODY {
            return Ok(());
        }
        let has_room = match &mut message.place {
            Some(place) => place.grow(more),
            None => {
                let place = self.room.wait(&self.account, self.is_owner).await;
                message.place.insert(place).grow(length + more)
            }
        };
        if has_room {
            Ok(())
        } else {
            told::refused(&self.request, Some(&self.account), "large-body", "no-room");
            Err(Stop::Because("busy"))
        }
    }

    /// Waits until the client is gone or cancels the call `id`: whether it did that. Whoever stops
    /// waiting may ask again.
    async fn cancelled(&mut self, id: usize) -> bool {
        if !self.abilities.cancel {
            self.client.left().await;
            return false;
        }
        loop {
            let Ok(piece) = self.client.piece().await else {
                return false;
            };
            if !piece.is_text && !piece.bytes.is_empty() {
                return false; // only a call may come like this
            }
            // Something longer is no cancel, and nothing else is heard now.
            if self.heard.len() <= LONGEST_CANCEL {
                self.heard.extend_from_slice(&piece.bytes);
            }
            if !piece.is_last {
                continue;
            }
            let said = std::mem::take(&mut self.heard);
            if said.is_empty() || said.len() > LONGEST_CANCEL {
                continue;
            }
            let Ok(frame) = Known::read(&said, &["type", "id"]) else {
                return false;
            };
            let is = |name, wanted: String| frame.get(name).is_some_and(|raw| raw.get() == wanted);
            if is("type", r#""cancel""#.to_owned()) && is("id", id.to_string()) {
                return true;
            }
        }
    }
}

/// How far the answer to a call is.
#[derive(Clone, Copy, Debug, PartialEq)]
enum End {
    Awaited,
    /// All of it was said.
    Told,
    Cancelled,
    /// Nobody waits for it.
    Lost,
}

/// A call's answer as messages with its ID.
struct Turn<'a, S> {
    link: &'a mut Link<S>,
    id: usize,
    end: End,
    /// The model server said that it is done.
    is_done: bool,
}

impl<S: AsyncRead + AsyncWrite + Unpin + Send> Turn<'_, S> {
    fn say(&mut self, kind: &str, more: &str) {
        let id = self.id;
        let words = format!(r#"{{"type":"{kind}","id":{id}{more}}}"#);
        self.link.client.say(&words);
    }

    async fn send(&mut self) -> bool {
        if self.link.client.flush().await.is_err() {
            self.end = End::Lost;
        }
        self.end != End::Lost
    }

    /// Says that the answer is not whole. The call may have begun, so nobody should send it again.
    async fn interrupted(&mut self) {
        self.say("interrupted", "");
        self.end = End::Told;
        self.send().await;
    }
}

fn headers(extra: Vec<(&'static str, String)>) -> String {
    let headers: BTreeMap<_, _> = extra.into_iter().collect();
    json!(headers).to_string()
}

impl<S: AsyncRead + AsyncWrite + Unpin + Send> Exchange for Turn<'_, S> {
    async fn gone(&mut self) {
        if self.end == End::Awaited {
            let is_cancelled = self.link.cancelled(self.id).await;
            self.end = if is_cancelled {
                End::Cancelled
            } else {
                End::Lost
            };
        }
    }

    async fn whole(&mut self, said: Said) {
        let Content::Whole(body) = &said.body else {
            return;
        };
        let Ok(body) = serde_json::from_slice::<&RawValue>(body) else {
            return self.interrupted().await;
        };
        let (status, headers) = (said.status.as_u16(), headers(said.extra));
        let more = format!(r#","status":{status},"body":{body},"headers":{headers}"#);
        self.say("result", &more);
        self.end = End::Told;
        self.send().await;
    }

    fn begin(&mut self, extra: Vec<(&'static str, String)>) {
        let more = format!(r#","status":200,"headers":{}"#, headers(extra));
        self.say("start", &more);
    }

    fn line(&mut self, line: Line) {
        if self.is_done || self.end != End::Awaited {
            return;
        }
        match line {
            Line::Event(event) => self.say("delta", &format!(r#","event":{event}"#)),
            Line::Done => self.is_done = true,
            Line::Odd => self.end = End::Cancelled, // nothing after it counts
            Line::Blank | Line::Comment | Line::Unknown => {}
        }
    }

    async fn flush(&mut self) -> bool {
        self.send().await && self.end == End::Awaited
    }

    async fn end(&mut self, whole: bool) {
        if self.end == End::Lost {
            return;
        }
        if !(whole && self.is_done) {
            return self.interrupted().await;
        }
        self.say("done", "");
        self.end = End::Told;
        self.send().await;
    }
}

#[cfg(test)]
mod tests {
    use tokio::io::{AsyncWriteExt as _, DuplexStream, duplex};

    use super::*;
    use crate::api::room::Rooms;

    fn link() -> (Link<DuplexStream>, DuplexStream) {
        let (server, client) = duplex(1 << 20);
        let link = Link {
            client: Socket::new(server, BytesMut::new(), "x"),
            abilities: Abilities::read("cancel,zlib"),
            room: Rooms::default().calls,
            account: "a".to_owned(),
            is_owner: false,
            request: String::new(),
            heard: BytesMut::new(),
        };
        (link, client)
    }

    /// The head of a text of `length` bytes, which has a mask of zeros.
    fn head(length: u8) -> [u8; 6] {
        [0x81, 0x80 | length, 0, 0, 0, 0]
    }

    #[tokio::test(start_paused = true)]
    async fn a_client_that_says_nothing_is_told_so_and_a_slow_one_may_finish() {
        let (mut link, mut client) = link();
        let began = Instant::now();
        // A ping, or a message without a word, is no sign of a call.
        client.write_all(&[0x89, 0x80, 0, 0, 0, 0]).await.unwrap();
        client.write_all(&head(0)).await.unwrap();
        let ends = began + IDLE;
        assert_eq!(link.message(ends).await, Err(Stop::Because("idle")));
        assert_eq!(began.elapsed(), IDLE);

        let ends = Instant::now() + IDLE;
        let slow = tokio::spawn(async move {
            tokio::time::sleep(IDLE - Duration::from_secs(5)).await;
            client.write_all(&head(4)).await.unwrap();
            client.write_all(b"d").await.unwrap();
            for byte in *b"one" {
                tokio::time::sleep(Duration::from_secs(4)).await;
                client.write_all(&[byte]).await.unwrap();
            }
            client.write_all(&head(4)).await.unwrap();
            client.write_all(b"h").await.unwrap();
            client
        });
        assert_eq!(link.message(ends).await.unwrap(), "done");
        assert!(Instant::now() > ends);
        let _client = slow.await.unwrap();
        let ends = Instant::now() + IDLE;
        let began = Instant::now();
        assert_eq!(link.message(ends).await, Err(Stop::Because("idle")));
        assert_eq!(began.elapsed(), Duration::from_secs(15)); // and not a minute for three bytes
    }

    #[tokio::test]
    async fn what_began_during_a_call_goes_on_after_it_unless_it_was_not_kept() {
        let (mut link, mut client) = link();
        let soon = Duration::from_millis(20);
        client.write_all(&head(6)).await.unwrap();
        client.write_all(b"aft").await.unwrap();
        assert!(timeout(soon, link.cancelled(1)).await.is_err());
        client.write_all(b"er!").await.unwrap();
        let ends = Instant::now() + IDLE;
        assert_eq!(link.message(ends).await.unwrap(), "after!");

        let head = [0x81, 0x80 | 126, 0xff, 0xff, 0, 0, 0, 0];
        client.write_all(&head).await.unwrap();
        client.write_all(&[b'x'; 60_000]).await.unwrap();
        assert!(timeout(soon, link.cancelled(1)).await.is_err());
        client.write_all(&[b'x'; 5535]).await.unwrap();
        assert_eq!(link.message(ends).await, Err(Stop::Gone));
    }

    #[test]
    fn there_are_so_many_sockets_and_no_more() {
        let open = Arc::new(Open::default());
        let mut seats: Vec<_> = (0..MOST)
            .map(|at| open.enter(&(at / MOST_OF_ONE).to_string()).unwrap())
            .collect();
        assert!(open.enter("another").is_none());
        seats.pop();
        assert!(open.enter("0").is_none());
        let last = open.enter("another");
        assert!(last.is_some());
        drop((seats, last));
        assert!(open.0.lock().unwrap().is_empty());
    }
}
