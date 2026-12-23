//! One request on a stream of an HTTP/2 or HTTP/3 connection.

use std::{future::Future, io, mem, time::Duration};

use bytes::{Buf, Bytes, BytesMut};
use http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode, request};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    net::unix::OwnedReadHalf,
    time::{timeout, timeout_at},
};

use crate::{
    api::{
        self, Content,
        room::{Patience, Place},
    },
    door::{Answered, Door, Look, Reply},
    head::{self, Framing, LARGEST_HEAD, ReplyHead},
    plain::Gathered,
    told::{Told, Via},
};

const PIECE: usize = 16 * 1024;
const PAGE_PIECE: usize = 64 * 1024;
const LONGEST_CHUNK_LINE: usize = 1024;
/// How long a client may pause in the rest of a body nobody reads any more.
const PAUSE: Duration = Duration::from_secs(10);

/// What a client sends after the head of its request.
pub trait Body: Send {
    /// The next piece, or `None` at the end.
    fn next(&mut self) -> impl Future<Output = io::Result<Option<Bytes>>> + Send;
}

/// The way back to the client.
pub trait Answer: Send {
    fn head(&mut self, reply: ReplyHead, last: bool)
    -> impl Future<Output = io::Result<()>> + Send;
    /// Sends a piece of the body, once the client has room for it.
    fn piece(&mut self, piece: Bytes) -> impl Future<Output = io::Result<()>> + Send;
    fn end(&mut self) -> impl Future<Output = io::Result<()>> + Send;
    /// Ends the stream with an error, so that half a reply never looks like a whole one.
    fn cut(&mut self, whose: Fault);
    /// Returns when the client no longer wants the reply.
    fn unwanted(&mut self) -> impl Future<Output = ()> + Send;
}

/// Whose doing it is that a stream ends early.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Fault {
    Client,
    Server,
}

enum Ended {
    Done,
    TooLarge,
    /// The body is not as long as the request said.
    Malformed,
    /// The client is gone, or no longer listens.
    Gone,
    /// The Python server broke off, for which this is the code.
    Failed(&'static str),
}

/// The reply began and did not end.
pub const CUT: &str = "reply-cut";

/// Answers one request.
pub async fn serve(
    request: &request::Parts,
    mut body: impl Body,
    mut answer: impl Answer,
    door: &Door,
    via: Via,
) -> io::Result<()> {
    let under_way = door.enter().await;
    let mut told = Told::new(via);
    let most = door.largest_body(request.method == Method::POST, request.uri.path());
    let is_too_large = match head::length(request) {
        Some(length) => length > most as u64,
        // No answer needs a body of unsaid length: it is measured as it is dropped.
        None => request.method == Method::POST && drain(&mut body, most).await > most,
    };
    if is_too_large {
        // By its length alone, whatever else is wrong with it.
        told.refused("too-large");
        let refused = ReplyHead::empty(StatusCode::PAYLOAD_TOO_LARGE);
        answer.head(refused, true).await?;
    } else if let Some(head) = head::as_http1(request) {
        let mut body = Replayed {
            first: Bytes::new(),
            rest: &mut body,
        };
        match answer_here(&head, &mut body, &mut answer, door, &mut told).await? {
            Answered::Reply(reply) => {
                body.first = Bytes::new(); // its place is free while the answer is sent
                if send(reply, &mut answer).await? {
                    told.ok();
                } else {
                    told.failed(CUT);
                }
            }
            Answered::Failed => {
                let failed = ReplyHead::empty(StatusCode::BAD_GATEWAY);
                answer.head(failed, true).await?;
            }
            Answered::HandOn => {
                let length = (head::length(request), most);
                pass_on(&head, length, &mut body, &mut answer, door, &mut told).await?;
            }
        }
    } else {
        told.refused("not-passed-on");
        let refused = ReplyHead::empty(StatusCode::BAD_REQUEST);
        answer.head(refused, true).await?;
    }
    drop((told, under_way));
    drain(&mut body, most).await;
    Ok(())
}

/// A body of which some was read already: that part comes first.
struct Replayed<'a, B> {
    first: Bytes,
    rest: &'a mut B,
}

impl<B: Body> Body for Replayed<'_, B> {
    async fn next(&mut self) -> io::Result<Option<Bytes>> {
        if self.first.is_empty() {
            self.rest.next().await
        } else {
            Ok(Some(mem::take(&mut self.first)))
        }
    }
}

/// The answer of this program. What it read of the body stays there for one that is handed on.
async fn answer_here(
    head: &[u8],
    body: &mut Replayed<'_, impl Body>,
    client: &mut impl Answer,
    door: &Door,
    told: &mut Told,
) -> io::Result<Answered> {
    let wanted = match door.look(head) {
        Look::Own(wanted) => wanted,
        Look::Say(wanted, short) => return Ok(Answered::Reply(door.short(&wanted, short, told))),
        Look::More => return Ok(Answered::Failed), // it is always whole
    };
    if let Some((_, length)) = wanted.body() {
        let mut place = match door.takes(&wanted, length, told).await {
            Ok(place) => place,
            Err(answered) => return Ok(answered),
        };
        let patience = api::patience(&wanted.path, length);
        let gathered = gather(body, length, &mut place, patience).await;
        if matches!(gathered, Gathered::NoRoom) {
            body.first = Bytes::new();
            return Ok(Answered::Reply(door.no_room(
                &wanted,
                place.account(),
                told,
            )));
        }
        body.first = place.hold(mem::take(&mut body.first));
        match gathered {
            Gathered::NoRoom => {} // answered above
            Gathered::Whole => {}
            Gathered::Slow => return Ok(Answered::Reply(door.not_whole(&wanted, true, told))),
            Gathered::Short => {
                // It is not as long as the request said: no answer, as HTTP/3 has it.
                told.refused("malformed");
                client.cut(Fault::Client);
                return Err(io::ErrorKind::InvalidData.into());
            }
        }
    }
    let answer = door.answer(&wanted, body.first.clone(), told);
    Ok(if api::ends_with_its_client(&wanted.path) {
        tokio::select! {
            answered = answer => answered,
            // Its place in line, or the model's reply, ends with it.
            () = client.unwanted() => return Err(io::ErrorKind::ConnectionAborted.into()),
        }
    } else {
        answer.await
    })
}

/// Reads a body of `length` bytes into its first part, for as long as `patience` lasts.
async fn gather(
    body: &mut Replayed<'_, impl Body>,
    length: usize,
    place: &mut Place,
    mut patience: Patience,
) -> Gathered {
    // What a client says it will send takes no memory until it comes.
    let mut read = BytesMut::new();
    let gathered = loop {
        if read.len() >= length {
            // More than was said is the client's mistake.
            break if read.len() == length {
                Gathered::Whole
            } else {
                Gathered::Short
            };
        }
        match timeout(patience.left(length - read.len()), body.rest.next()).await {
            Ok(Ok(Some(piece))) if !place.grow(piece.len()) => break Gathered::NoRoom,
            Ok(Ok(Some(piece))) => read.extend_from_slice(&piece),
            Ok(_) => break Gathered::Short,
            Err(_) => break Gathered::Slow,
        }
    };
    body.first = read.freeze();
    gathered
}

/// Reads and drops what is left of a body once its answer is sent. Some clients send all of it
/// before they read the answer, and take a stream that ends before that for a failure.
/// Returns how much it dropped: no more than a piece past `most`.
async fn drain(body: &mut impl Body, most: usize) -> usize {
    let mut dropped = 0;
    while dropped <= most
        && let Ok(Ok(Some(piece))) = timeout(PAUSE, body.next()).await
    {
        dropped += piece.len();
    }
    dropped
}

/// Returns whether nothing was missing.
async fn send(reply: Reply, answer: &mut impl Answer) -> io::Result<bool> {
    let mut headers = HeaderMap::new();
    for (name, value) in reply.headers {
        if !matches!(name, "Connection" | "Transfer-Encoding") {
            let name = HeaderName::from_bytes(name.as_bytes()).map_err(io::Error::other)?;
            headers.append(
                name,
                HeaderValue::from_str(&value).map_err(io::Error::other)?,
            );
        }
    }
    let head = ReplyHead {
        status: reply.status,
        headers,
        framing: match &reply.body {
            Content::Whole(body) => Framing::Length(body.len() as u64),
            Content::Pieces(pieces) => pieces.size.map_or(Framing::Chunked, Framing::Length),
        },
    };
    answer.head(head, false).await?;
    let until = match &reply.body {
        Content::Pieces(pieces) => pieces.until,
        Content::Whole(_) => None,
    };
    let sent = send_body(reply.body, answer);
    let is_whole = match until {
        Some(until) => timeout_at(until, sent).await.unwrap_or(Ok(false))?,
        None => sent.await?,
    };
    if is_whole {
        answer.end().await?;
    } else {
        answer.cut(Fault::Server);
    }
    Ok(is_whole)
}

/// Whether nothing was missing.
async fn send_body(body: Content, answer: &mut impl Answer) -> io::Result<bool> {
    match body {
        Content::Whole(mut body) => {
            while body.has_remaining() {
                answer
                    .piece(body.split_to(body.len().min(PAGE_PIECE)))
                    .await?;
            }
        }
        Content::Pieces(mut pieces) => loop {
            let piece = tokio::select! {
                piece = pieces.taken.recv() => piece,
                () = answer.unwanted() => return Err(io::ErrorKind::ConnectionAborted.into()),
            };
            match piece {
                None => return Ok(false),
                Some(piece) if piece.is_empty() => break,
                Some(mut piece) => {
                    while piece.has_remaining() {
                        let part = piece.split_to(piece.len().min(PAGE_PIECE));
                        answer.piece(part).await?;
                    }
                }
            }
        },
    }
    Ok(true)
}

async fn pass_on(
    head: &[u8],
    (length, most): (Option<u64>, usize),
    body: &mut impl Body,
    answer: &mut impl Answer,
    door: &Door,
    told: &mut Told,
) -> io::Result<()> {
    let Ok(server) = door.hand_on(told).await else {
        let failed = ReplyHead::empty(StatusCode::BAD_GATEWAY);
        return answer.head(failed, true).await;
    };
    let (from_server, mut to_server) = server.into_split();
    let up = async {
        let mut heard = to_server.write_all(head).await.is_ok();
        let mut sent = 0;
        loop {
            match body.next().await {
                Ok(Some(piece)) => {
                    sent += piece.len();
                    if sent > most {
                        return Ended::TooLarge;
                    }
                    if length.is_some_and(|length| sent as u64 > length) {
                        return Ended::Malformed;
                    }
                    heard = heard && to_server.write_all(&piece).await.is_ok();
                }
                Ok(None) if length.is_some_and(|length| (sent as u64) < length) => {
                    return Ended::Malformed;
                }
                Ok(None) => break,
                Err(_) => return Ended::Gone,
            }
        }
        // Its end is not told: it would read as the client leaving. The length says how much came.
        std::future::pending().await
    };
    let mut started = false;
    let ended = tokio::select! {
        ended = down(from_server, answer, &mut started, head.starts_with(b"HEAD ")) => ended,
        ended = up => ended,
    };
    match ended {
        Ended::Done => told.ok(),
        Ended::Failed(why) => told.failed(why),
        Ended::TooLarge => told.refused("too-large"),
        Ended::Malformed => told.refused("malformed"),
        Ended::Gone => {}
    }
    match ended {
        Ended::TooLarge if !started => {
            let refused = ReplyHead::empty(StatusCode::PAYLOAD_TOO_LARGE);
            answer.head(refused, true).await
        }
        Ended::Malformed => {
            answer.cut(Fault::Client);
            Err(io::ErrorKind::InvalidData.into())
        }
        Ended::TooLarge | Ended::Gone | Ended::Failed(CUT) => {
            answer.cut(Fault::Server);
            Err(io::ErrorKind::ConnectionAborted.into())
        }
        Ended::Done | Ended::Failed(_) => Ok(()),
    }
}

async fn down(
    from_server: OwnedReadHalf,
    answer: &mut impl Answer,
    started: &mut bool,
    asked_for_head: bool,
) -> Ended {
    let mut server = Server::new(from_server);
    let head = tokio::select! {
        head = server.head() => head,
        () = answer.unwanted() => return Ended::Gone,
    };
    let Ok(head) = head else {
        *started = true;
        let failed = ReplyHead::empty(StatusCode::BAD_GATEWAY);
        return match answer.head(failed, true).await {
            Ok(()) => Ended::Failed("no-reply"),
            Err(_) => Ended::Gone,
        };
    };
    let head = ReplyHead::read(&head, asked_for_head);
    let mut left = head.framing;
    *started = true;
    if answer.head(head, false).await.is_err() {
        return Ended::Gone;
    }
    loop {
        let piece = tokio::select! {
            piece = server.piece(&mut left) => piece,
            () = answer.unwanted() => return Ended::Gone,
        };
        let sent = match piece {
            Ok(Some(piece)) => answer.piece(piece).await,
            Ok(None) => {
                return match answer.end().await {
                    Ok(()) => Ended::Done,
                    Err(_) => Ended::Gone,
                };
            }
            Err(_) => return Ended::Failed(CUT),
        };
        if sent.is_err() {
            return Ended::Gone;
        }
    }
}

/// The Python server's reply, as it writes it.
struct Server<R> {
    from: R,
    read: BytesMut,
    /// What is left of the chunk being read.
    chunk: u64,
    past_first: bool,
}

impl<R: AsyncRead + Unpin> Server<R> {
    fn new(from: R) -> Self {
        Self {
            from,
            read: BytesMut::with_capacity(PIECE),
            chunk: 0,
            past_first: false,
        }
    }

    /// Reads more, and errs at the end.
    async fn more(&mut self) -> io::Result<()> {
        self.read.reserve(PIECE);
        match self.from.read_buf(&mut self.read).await? {
            0 => Err(io::ErrorKind::UnexpectedEof.into()),
            _ => Ok(()),
        }
    }

    /// Reads up to `end` and past it, and errs when it does not come within `longest` bytes.
    async fn up_to(&mut self, end: &[u8], longest: usize) -> io::Result<Bytes> {
        loop {
            let found = self.read.windows(end.len()).position(|bytes| bytes == end);
            if let Some(at) = found {
                let before = self.read.split_to(at).freeze();
                self.read.advance(end.len());
                return Ok(before);
            }
            if self.read.len() >= longest {
                return Err(io::ErrorKind::InvalidData.into());
            }
            self.more().await?;
        }
    }

    async fn head(&mut self) -> io::Result<Bytes> {
        self.up_to(b"\r\n\r\n", LARGEST_HEAD).await
    }

    /// The next piece of the body, `None` after the last, and an error when it stops before that.
    async fn piece(&mut self, left: &mut Framing) -> io::Result<Option<Bytes>> {
        match left {
            Framing::Length(0) => Ok(None),
            Framing::Length(left) => {
                let piece = self.some(*left).await?;
                *left -= piece.len() as u64;
                Ok(Some(piece))
            }
            Framing::UntilTheEnd => match self.some(u64::MAX).await {
                Ok(piece) => Ok(Some(piece)),
                Err(error) if error.kind() == io::ErrorKind::UnexpectedEof => Ok(None),
                Err(error) => Err(error),
            },
            Framing::Chunked => self.chunk().await,
        }
    }

    async fn some(&mut self, most: u64) -> io::Result<Bytes> {
        if self.read.is_empty() {
            self.more().await?;
        }
        let most = usize::try_from(most).unwrap_or(usize::MAX);
        Ok(self.read.split_to(self.read.len().min(most)).freeze())
    }

    /// A piece of what a chunked reply holds.
    async fn chunk(&mut self) -> io::Result<Option<Bytes>> {
        if self.chunk == 0 {
            if self.past_first {
                self.up_to(b"\r\n", 2).await?; // the line end after the chunk before
            }
            let line = self.up_to(b"\r\n", LONGEST_CHUNK_LINE).await?;
            self.chunk = std::str::from_utf8(&line)
                .ok()
                .and_then(|line| line.split(';').next())
                .and_then(|size| u64::from_str_radix(size.trim(), 16).ok())
                .ok_or(io::ErrorKind::InvalidData)?;
            self.past_first = true;
            if self.chunk == 0 {
                return Ok(None);
            }
        }
        let piece = self.some(self.chunk).await?;
        self.chunk -= piece.len() as u64;
        Ok(Some(piece))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::Pieces;

    async fn read(reply: &[u8]) -> (io::Result<()>, Vec<u8>) {
        let mut server = Server::new(reply);
        let head = server.head().await.unwrap();
        let mut left = ReplyHead::read(&head, false).framing;
        let mut body = Vec::new();
        loop {
            match server.piece(&mut left).await {
                Ok(Some(piece)) => body.extend_from_slice(&piece),
                Ok(None) => return (Ok(()), body),
                Err(error) => return (Err(error), body),
            }
        }
    }

    #[tokio::test]
    async fn a_whole_body_ends_and_one_cut_short_errs() {
        let chunked = "HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n";
        for (reply, whole, body) in [
            (
                format!("{chunked}5;a=b\r\nhello\r\n1\r\n!\r\n0\r\n\r\n"),
                true,
                "hello!",
            ),
            (format!("{chunked}5\r\nhello\r\n"), false, "hello"),
            (format!("{chunked}5\r\nhel"), false, "hel"),
            (format!("{chunked}5\r\nhello\r\nZZ\r\n"), false, "hello"),
            (chunked.to_owned(), false, ""),
            (
                "HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello".to_owned(),
                true,
                "hello",
            ),
            (
                "HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nhello".to_owned(),
                false,
                "hello",
            ),
            ("HTTP/1.1 200 OK\r\n\r\nhello".to_owned(), true, "hello"),
        ] {
            let (ended, read) = read(reply.as_bytes()).await;
            assert_eq!(
                (ended.is_ok(), read.as_slice()),
                (whole, body.as_bytes()),
                "{reply:?}"
            );
        }
    }

    /// A client that sends a piece every so often, without end.
    struct Endless(Duration);

    impl Body for Endless {
        async fn next(&mut self) -> io::Result<Option<Bytes>> {
            tokio::time::sleep(self.0).await;
            Ok(Some(Bytes::from_static(&[0; 100])))
        }
    }

    #[tokio::test(start_paused = true)]
    async fn the_rest_of_a_body_is_dropped_up_to_a_size_and_a_pause() {
        let began = tokio::time::Instant::now();
        drain(&mut Endless(Duration::from_secs(1)), 1000).await;
        assert_eq!(began.elapsed().as_secs(), 11);
        drain(&mut Endless(PAUSE * 2), 1000).await;
        assert_eq!(began.elapsed().as_secs(), 11 + PAUSE.as_secs());
    }

    /// A client that makes room for a piece every second.
    #[derive(Default)]
    struct Drips {
        taken: usize,
        ended: Option<Fault>,
    }

    impl Answer for Drips {
        async fn head(&mut self, _: ReplyHead, _: bool) -> io::Result<()> {
            Ok(())
        }

        async fn piece(&mut self, _: Bytes) -> io::Result<()> {
            tokio::time::sleep(Duration::from_secs(1)).await;
            self.taken += 1;
            Ok(())
        }

        async fn end(&mut self) -> io::Result<()> {
            panic!("half a reply is not a whole one");
        }

        fn cut(&mut self, whose: Fault) {
            self.ended = Some(whose);
        }

        async fn unwanted(&mut self) {
            std::future::pending().await
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_reply_with_a_time_ends_with_it_though_the_client_goes_on_taking() {
        let (pieces, taken) = tokio::sync::mpsc::channel(1);
        let gives = tokio::spawn(async move {
            while pieces.send(Bytes::from_static(b"sound")).await.is_ok() {}
        });
        let began = tokio::time::Instant::now();
        let reply = Reply {
            status: StatusCode::OK,
            headers: Vec::new(),
            body: Content::Pieces(
                Pieces {
                    size: Some(1 << 20),
                    taken,
                    until: Some(began + Duration::from_millis(9_500)),
                }
                .into(),
            ),
        };
        let mut client = Drips::default();
        assert!(!send(reply, &mut client).await.unwrap());
        assert_eq!((client.taken, client.ended), (9, Some(Fault::Server)));
        assert!((9..=10).contains(&began.elapsed().as_secs()));
        gives.await.unwrap(); // nothing is held for it any more
    }

    #[tokio::test]
    async fn a_reply_head_past_the_limit_or_cut_off_errs() {
        let long = [b'a'; LARGEST_HEAD + 1];
        assert!(Server::new(&long[..]).head().await.is_err());
        assert!(
            Server::new(&b"HTTP/1.1 200 OK\r\n"[..])
                .head()
                .await
                .is_err()
        );
    }
}
