//! HTTP/1.1, over TLS or not: one request a connection, as the Python server also has it.

use std::{
    io,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use bytes::{Buf as _, Bytes, BytesMut};
use http::StatusCode;
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    sync::Semaphore,
    time::{Instant, timeout, timeout_at},
};

use crate::{
    api::{
        self, Content,
        room::{Patience, Place},
    },
    door::{Answered, Door, Look, Reply},
    head::{Framing, LARGEST_HEAD, ReplyHead},
    socket::Socket,
    streams::CUT,
    told::{self, Full, Told, Via},
};

/// How long a client may stay silent before its request is whole.
const SILENCE: Duration = Duration::from_secs(10);
/// How long the head of a request may take as a whole.
const LONGEST_HEAD: Duration = Duration::from_secs(30);
/// How long to wait for the rest of a request that is refused by its head.
const LAST_BYTES: Duration = Duration::from_millis(500);
/// How long a client may take nothing of its reply.
pub const STALL: Duration = Duration::from_secs(60);
const PIECE: usize = 64 * 1024;

/// Serves plain HTTP until the task ends, `most` connections at once and no more.
pub async fn accept(listener: TcpListener, most: usize, door: Arc<Door>) {
    let slots = Arc::new(Semaphore::new(most));
    loop {
        let client = next(&listener).await;
        let Ok(slot) = Arc::clone(&slots).try_acquire_owned() else {
            told::full(Full::Http1);
            continue; // the connection closes
        };
        let door = Arc::clone(&door);
        tokio::spawn(async move {
            // A client that left is no error of ours.
            let _ = serve(client, &door).await;
            drop(slot);
        });
    }
}

/// The next connection. Without room for one (too many open files) it waits a moment.
pub async fn next(listener: &TcpListener) -> TcpStream {
    loop {
        match listener.accept().await {
            Ok((client, _)) => {
                // Each piece of a reply leaves at once.
                let _ = client.set_nodelay(true);
                return client;
            }
            Err(error) => told::no_connection(&error),
        }
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
}

/// Answers the one request of a connection.
pub async fn serve<S>(mut client: S, door: &Door) -> io::Result<()>
where
    S: AsyncRead + AsyncWrite + Unpin + Send,
{
    let mut read = BytesMut::with_capacity(4096);
    let wanted = match head(&mut client, &mut read, |read| door.look(read)).await? {
        Look::Own(wanted) => wanted,
        Look::Say(wanted, short) => {
            let mut told = Told::new(Via::Http1);
            let reply = door.short(&wanted, short, &mut told);
            write_reply(&mut client, reply, false).await?;
            if !wanted.path.is_empty() {
                told.ok();
            }
            // What still comes of its body is dropped, so that the answer is not lost with it.
            drain(&mut client, PIECE, Patience::new(LAST_BYTES, LAST_BYTES)).await;
            return Ok(());
        }
        Look::More => return Ok(()), // the client is gone, or too slow
    };
    let under_way = door.enter().await;
    let mut told = Told::new(Via::Http1);
    let mut whole = Bytes::new();
    if let Some(call) = &wanted.call
        && let Some(accept) = &call.upgrade
    {
        match door.open(&wanted, &mut told).await {
            Ok(opened) => {
                drop(under_way); // each turn is, and not the time between them
                read.advance(call.head);
                opened
                    .serve(Socket::new(client, read, accept), door.requests())
                    .await;
                told.ok();
                return Ok(());
            }
            Err(Answered::Reply(reply)) => {
                write_reply(&mut client, reply, false).await?;
                told.ok();
                return Ok(());
            }
            Err(Answered::Failed) => return client.shutdown().await,
            Err(Answered::HandOn) => return pass_on(client, &read, door, &mut told).await,
        }
    }
    let (head, length) = wanted.body().unwrap_or_default();
    let mut patience = api::patience(&wanted.path, length);
    let mut unread = 0;
    let gathered = match door.takes(&wanted, length, &mut told).await {
        Ok(mut place) => {
            let size = head + length;
            if read.len() < size && wanted.call.as_ref().is_some_and(|call| call.waits) {
                write(&mut client, b"HTTP/1.1 100 Continue\r\n\r\n").await?;
            }
            let gathered = gather(&mut client, &mut read, size, &mut place, &mut patience).await?;
            if matches!(gathered, Gathered::NoRoom) {
                unread = size.saturating_sub(read.len());
                read = BytesMut::new();
                let refused = door.no_room(&wanted, place.account(), &mut told);
                Err(Answered::Reply(refused))
            } else {
                whole = place.hold(read.split().freeze());
                Ok(gathered)
            }
        }
        Err(answered) => {
            unread = head.saturating_add(length).saturating_sub(read.len());
            whole = read.split().freeze();
            Err(answered)
        }
    };
    let answered = match gathered {
        Err(answered) => answered,
        Ok(Gathered::Whole) => {
            let body = whole.slice(head..head + length);
            let answer = door.answer(&wanted, body, &mut told);
            if api::ends_with_its_client(&wanted.path) {
                tokio::select! {
                    answered = answer => answered,
                    () = left(&mut client) => return Ok(()),
                }
            } else {
                answer.await
            }
        }
        Ok(cut) => {
            let is_slow = matches!(cut, Gathered::Slow);
            Answered::Reply(door.not_whole(&wanted, is_slow, &told))
        }
    };
    match answered {
        Answered::Reply(reply) => {
            drop(whole); // its place is free while the answer is sent
            let watches = api::ends_with_its_client(&wanted.path);
            if write_reply(&mut client, reply, watches).await? {
                told.ok();
            } else {
                told.failed(CUT);
            }
            // Of a body that is far too long not all is waited for.
            let unread = unread.min(door.largest_body(true, &wanted.path));
            drain(&mut client, unread, api::patience(&wanted.path, unread)).await;
            return Ok(());
        }
        Answered::Failed => return client.shutdown().await,
        Answered::HandOn => {}
    }
    if whole.is_empty() {
        whole = read.freeze();
    }
    pass_on(client, &whole, door, &mut told).await
}

/// Reads until `look` knows what the request is. `More` when the client left before that, or took too
/// long.
async fn head(
    client: &mut (impl AsyncRead + Unpin),
    read: &mut BytesMut,
    look: impl Fn(&[u8]) -> Look,
) -> io::Result<Look> {
    let ends = Instant::now() + LONGEST_HEAD;
    loop {
        let known = look(read);
        if known != Look::More {
            return Ok(known);
        }
        let patience = SILENCE.min(ends.saturating_duration_since(Instant::now()));
        match timeout(patience, client.read_buf(read)).await {
            Ok(Ok(1..)) => {}
            Ok(Err(error)) => return Err(error),
            Ok(Ok(0)) | Err(_) => return Ok(Look::More),
        }
    }
}

/// Waits until a client that has sent its whole request is gone.
async fn left(client: &mut (impl AsyncRead + Unpin)) {
    while matches!(client.read(&mut [0; 64]).await, Ok(1..)) {}
}

/// Reads and drops the `left` bytes of a body once its answer is sent. A client may send all of it
/// before it reads the answer, which a connection that closes earlier would lose.
async fn drain(client: &mut (impl AsyncRead + Unpin), mut left: usize, mut patience: Patience) {
    let mut dropped = vec![0; if left > 0 { PIECE } else { 0 }];
    while left > 0
        && let Ok(Ok(read @ 1..)) = timeout(patience.left(left), client.read(&mut dropped)).await
    {
        left = left.saturating_sub(read);
    }
}

/// How the body of a request came.
pub enum Gathered {
    Whole,
    /// The client stopped sending before its end.
    Short,
    Slow,
    /// There was no room for the rest of it.
    NoRoom,
}

/// Reads on until there are `whole` bytes, for as long as `patience` lasts.
async fn gather(
    client: &mut (impl AsyncRead + Unpin),
    read: &mut BytesMut,
    whole: usize,
    place: &mut Place,
    patience: &mut Patience,
) -> io::Result<Gathered> {
    while read.len() < whole {
        match timeout(patience.left(whole - read.len()), client.read_buf(read)).await {
            Ok(Ok(0)) => return Ok(Gathered::Short),
            Ok(Ok(count)) if !place.grow(count) => return Ok(Gathered::NoRoom),
            Ok(Ok(_)) => {}
            Ok(Err(error)) => return Err(error),
            Err(_) => return Ok(Gathered::Slow),
        }
    }
    Ok(Gathered::Whole)
}

/// Returns whether nothing was missing. One that `watches` ends as soon as the client is gone, and
/// not only at the next piece.
async fn write_reply(
    client: &mut (impl AsyncRead + AsyncWrite + Unpin),
    reply: Reply,
    watches: bool,
) -> io::Result<bool> {
    let reason = match reply.status {
        // Their names since RFC 9110.
        StatusCode::PAYLOAD_TOO_LARGE => "Content Too Large",
        StatusCode::UNPROCESSABLE_ENTITY => "Unprocessable Content",
        status => status.canonical_reason().unwrap_or_default(),
    };
    let mut head = format!("HTTP/1.1 {} {reason}\r\n", reply.status.as_str());
    for (name, value) in &reply.headers {
        head.extend([name, ": ", value, "\r\n"]);
    }
    head.push_str("\r\n");
    write(client, head.as_bytes()).await?;
    let until = match &reply.body {
        Content::Pieces(pieces) => pieces.until,
        Content::Whole(_) => None,
    };
    let sent = write_body(client, reply.body, watches);
    let is_whole = match until {
        Some(until) => timeout_at(until, sent).await??,
        None => sent.await?,
    };
    client.shutdown().await?;
    Ok(is_whole)
}

async fn write_body(
    client: &mut (impl AsyncRead + AsyncWrite + Unpin),
    body: Content,
    watches: bool,
) -> io::Result<bool> {
    Ok(match body {
        Content::Whole(body) => {
            write(client, &body).await?;
            true
        }
        Content::Pieces(mut pieces) => loop {
            let piece = tokio::select! {
                biased;
                piece = pieces.taken.recv() => piece,
                () = left(client), if watches => return Err(io::ErrorKind::ConnectionAborted.into()),
            };
            match piece {
                None => break false,
                Some(piece) if piece.is_empty() => {
                    if pieces.size.is_none() {
                        write(client, LAST_CHUNK).await?;
                    }
                    break true;
                }
                Some(piece) if pieces.size.is_some() => write(client, &piece).await?,
                Some(piece) => {
                    write(client, format!("{:x}\r\n", piece.len()).as_bytes()).await?;
                    write(client, &piece).await?;
                    write(client, b"\r\n").await?;
                }
            }
        },
    })
}

/// Writes all of `bytes` to a client, as long as it goes on taking some.
async fn write(client: &mut (impl AsyncWrite + Unpin), mut bytes: &[u8]) -> io::Result<()> {
    while !bytes.is_empty() {
        let part = &bytes[..bytes.len().min(PIECE)];
        let taken = timeout(STALL, client.write(part)).await??;
        if taken == 0 {
            return Err(io::ErrorKind::WriteZero.into());
        }
        bytes = &bytes[taken..];
    }
    timeout(STALL, client.flush()).await?
}

/// Joins a client to the Python server, byte for byte, until the reply ends or the client is gone.
async fn pass_on<S>(client: S, read: &[u8], door: &Door, told: &mut Told) -> io::Result<()>
where
    S: AsyncRead + AsyncWrite + Unpin,
{
    let (mut from_server, mut to_server) = door.hand_on(told).await?.into_split();
    let (mut from_client, mut to_client) = tokio::io::split(client);
    let gone = AtomicBool::new(false);
    let up = async {
        // The server may answer without reading everything: what follows is read and dropped.
        let mut heard = to_server.write_all(read).await.is_ok();
        let mut bytes = vec![0; PIECE / 4];
        loop {
            match from_client.read(&mut bytes).await {
                Ok(0) => break,
                Ok(count) => heard = heard && to_server.write_all(&bytes[..count]).await.is_ok(),
                Err(error) => return error,
            }
        }
        gone.store(true, Ordering::Relaxed);
        let _ = to_server.shutdown().await;
        std::future::pending().await // it only stopped sending: the reply goes on
    };
    let down = async {
        let mut bytes = vec![0; PIECE];
        let mut seen = Seen::new(read);
        let broke_off = loop {
            match from_server.read(&mut bytes).await {
                Ok(0) => break false,
                Ok(count) => {
                    seen.piece(&bytes[..count]);
                    write(&mut to_client, &bytes[..count]).await?;
                }
                Err(_) => break true,
            }
        };
        to_client.shutdown().await?;
        io::Result::Ok(seen.problem(broke_off))
    };
    let problem = tokio::select! {
        ended = down => ended?,
        error = up => return Err(error),
    };
    match problem {
        None => told.ok(),
        // The client had ended its side: then the server may well stop before a whole reply.
        Some(_) if gone.load(Ordering::Relaxed) => {}
        Some(why) => told.failed(why),
    }
    Ok(())
}

/// Follows a reply that is passed on as it is, to say afterwards whether it was a whole one.
struct Seen {
    asked_for_head: bool,
    /// What came, until the head is whole.
    head: Vec<u8>,
    framing: Option<Framing>,
    /// It became a WebSocket, which may end anyhow.
    upgraded: bool,
    body: u64,
    last: [u8; LAST_CHUNK.len()],
}

const HEAD_END: &[u8] = b"\r\n\r\n";
const LAST_CHUNK: &[u8] = b"0\r\n\r\n";

impl Seen {
    /// `request` is what was read of it, which may be less than its first word.
    fn new(request: &[u8]) -> Self {
        Self {
            asked_for_head: request
                .iter()
                .zip(b"HEAD ")
                .all(|(one, other)| one == other),
            head: Vec::new(),
            framing: None,
            upgraded: false,
            body: 0,
            last: [0; LAST_CHUNK.len()],
        }
    }

    fn piece(&mut self, piece: &[u8]) {
        if self.framing.is_some() {
            return self.of_body(piece);
        }
        if self.head.len() > LARGEST_HEAD {
            return;
        }
        let from = self.head.len().saturating_sub(HEAD_END.len() - 1);
        self.head.extend_from_slice(piece);
        let ends = |bytes: &[u8]| bytes == HEAD_END;
        if let Some(at) = self.head[from..].windows(HEAD_END.len()).position(ends) {
            let mut head = std::mem::take(&mut self.head);
            let body = head.split_off(from + at + HEAD_END.len());
            head.truncate(from + at);
            let reply = ReplyHead::read(&head, self.asked_for_head);
            self.upgraded = reply.status == StatusCode::SWITCHING_PROTOCOLS;
            self.framing = Some(reply.framing);
            self.of_body(&body);
        }
    }

    fn of_body(&mut self, piece: &[u8]) {
        self.body += piece.len() as u64;
        let new = &piece[piece.len().saturating_sub(self.last.len())..];
        self.last.rotate_left(new.len());
        let kept = self.last.len() - new.len();
        self.last[kept..].copy_from_slice(new);
    }

    /// What was wrong with the reply, by the names `streams` has for it.
    fn problem(&self, broke_off: bool) -> Option<&'static str> {
        let whole = match self.framing {
            None if self.head.is_empty() => return Some("no-reply"),
            None => false,
            Some(Framing::Length(length)) => self.body >= length,
            Some(Framing::Chunked) => self.last == LAST_CHUNK,
            Some(Framing::UntilTheEnd) => self.upgraded || !broke_off,
        };
        (!whole).then_some(CUT)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::Pieces;

    #[tokio::test(start_paused = true)]
    async fn a_reply_with_a_time_ends_with_it_though_the_client_goes_on_taking() {
        let (pieces, taken) = tokio::sync::mpsc::channel(1);
        let gives = tokio::spawn(async move {
            while pieces.send(Bytes::from_static(&[0; 100])).await.is_ok() {}
        });
        let (mut server, mut client) = tokio::io::duplex(1);
        let takes = tokio::spawn(async move {
            let mut taken = 0;
            while client.read(&mut [0]).await.is_ok_and(|read| read > 0) {
                taken += 1;
                tokio::time::sleep(STALL / 2).await;
            }
            taken
        });
        let began = tokio::time::Instant::now();
        let reply = Reply {
            status: StatusCode::OK,
            headers: Vec::new(),
            body: Content::Pieces(
                Pieces {
                    size: Some(1 << 20),
                    taken,
                    until: Some(began + STALL * 50),
                }
                .into(),
            ),
        };
        let ended = write_reply(&mut server, reply, false).await;
        assert_eq!(ended.unwrap_err().kind(), io::ErrorKind::TimedOut);
        assert_eq!(began.elapsed().as_secs(), (STALL * 50).as_secs());
        drop(server);
        gives.await.unwrap(); // nothing is held for it any more
        assert!(takes.await.unwrap() > 90, "it took some all the time");
    }

    #[tokio::test(start_paused = true)]
    async fn a_head_that_comes_a_byte_at_a_time_is_not_waited_for_without_end() {
        let (mut server, mut client) = tokio::io::duplex(64);
        tokio::spawn(async move {
            while client.write_all(b"a").await.is_ok() {
                tokio::time::sleep(SILENCE - Duration::from_secs(1)).await;
            }
        });
        let began = tokio::time::Instant::now();
        let look = |read: &[u8]| match read.len() {
            ..1000 => Look::More,
            _ => panic!("nobody waits for so long"),
        };
        let found = head(&mut server, &mut BytesMut::new(), look).await;
        assert_eq!(found.unwrap(), Look::More);
        assert_eq!(began.elapsed(), LONGEST_HEAD);
    }

    #[test]
    fn a_reply_that_is_not_whole_is_seen_however_it_is_cut_into_pieces() {
        let (cut, none) = (Some(CUT), Some("no-reply"));
        for (request, reply, broke_off, problem) in [
            ("GET ", "", false, none),
            ("GET ", "HTTP/1.1 200 OK\r\nContent-Le", false, cut),
            (
                "GET ",
                "HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello",
                false,
                None,
            ),
            // The server closed before it had read a whole body, after a whole reply.
            (
                "POST ",
                "HTTP/1.1 413 No\r\nContent-Length: 0\r\n\r\n",
                true,
                None,
            ),
            (
                "GET ",
                "HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nhello",
                false,
                cut,
            ),
            (
                "HEAD ",
                "HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n",
                false,
                None,
            ),
            (
                "HE",
                "HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n",
                false,
                None,
            ),
            ("GET ", "HTTP/1.1 200 OK\r\n\r\nhello", false, None),
            ("GET ", "HTTP/1.1 200 OK\r\n\r\nhello", true, cut),
            (
                "GET ",
                "HTTP/1.1 101 Switching Protocols\r\n\r\nhello",
                true,
                None,
            ),
            (
                "GET ",
                "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n",
                false,
                None,
            ),
            (
                "GET ",
                "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n",
                false,
                cut,
            ),
        ] {
            for size in [1, 3, 1000] {
                let mut seen = Seen::new(request.as_bytes());
                for piece in reply.as_bytes().chunks(size) {
                    seen.piece(piece);
                }
                assert_eq!(seen.problem(broke_off), problem, "{size} {reply:?}");
            }
        }
    }
}
