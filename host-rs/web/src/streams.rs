//! One request on a stream of an HTTP/2 or HTTP/3 connection.

use std::{future::Future, io, mem, time::Duration};

use bytes::{Buf, Bytes, BytesMut};
use http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode, request};
use tokio::time::{timeout, timeout_at};

use crate::{
    api::{
        self, Content,
        room::{Patience, Place},
    },
    door::{Answered, Door, Look, Reply},
    head::{self, ReplyHead},
    plain::Gathered,
    told::{Told, Via},
};

const PAGE_PIECE: usize = 64 * 1024;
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

/// The answer of this program.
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

#[cfg(test)]
mod tests {
    use super::*;
    use crate::api::Pieces;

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
}
