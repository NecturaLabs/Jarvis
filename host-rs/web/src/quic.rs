//! `quinn` as `h3` wants it, with one thing the ready-made adapter hides: when a client stops
//! taking a reply (`Stops`), also while there is nothing to send it.

use std::{
    collections::HashMap,
    future::Future,
    pin::Pin,
    sync::{Arc, Mutex, PoisonError},
    task::{Context, Poll, ready},
};

use bytes::{Buf, Bytes, BytesMut};
use h3::{
    error::Code,
    quic::{
        self, BidiStream, ConnectionErrorIncoming, OpenStreams, RecvStream, SendStream,
        StreamErrorIncoming, StreamId, WriteBuf,
    },
};
use quinn::{ReadError, VarInt, WriteError};

const PIECE: usize = 16 * 1024;

type Later<T> = Pin<Box<dyn Future<Output = T> + Send + Sync>>;
type Accepted<T> = Result<T, quinn::ConnectionError>;

/// Ends when the client stops the reply, or the connection is gone.
pub type Stop = Later<()>;

/// The `Stop` of each open request of a connection, by its stream.
#[derive(Clone, Default)]
pub struct Stops(Arc<Mutex<HashMap<StreamId, Stop>>>);

impl Stops {
    /// Takes the one of a stream, which is there from when the stream is accepted until it ends.
    pub fn take(&self, stream: StreamId) -> Option<Stop> {
        let mut stops = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        stops.remove(&stream)
    }

    fn put(&self, stream: StreamId, stop: Stop) {
        let mut stops = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        stops.insert(stream, stop);
    }
}

/// A client's connection.
pub struct Connection {
    opener: Opener,
    both: Later<Accepted<(quinn::SendStream, quinn::RecvStream)>>,
    one: Later<Accepted<quinn::RecvStream>>,
    stops: Stops,
}

impl Connection {
    pub fn new(client: quinn::Connection) -> (Self, Stops) {
        let stops = Stops::default();
        let connection = Self {
            both: accept_both(&client),
            one: accept_one(&client),
            opener: Opener::new(client),
            stops: stops.clone(),
        };
        (connection, stops)
    }
}

fn accept_both(
    client: &quinn::Connection,
) -> Later<Accepted<(quinn::SendStream, quinn::RecvStream)>> {
    let client = client.clone();
    Box::pin(async move { client.accept_bi().await })
}

fn accept_one(client: &quinn::Connection) -> Later<Accepted<quinn::RecvStream>> {
    let client = client.clone();
    Box::pin(async move { client.accept_uni().await })
}

impl<B: Buf> quic::Connection<B> for Connection {
    type RecvStream = Receiving;
    type OpenStreams = Opener;

    fn poll_accept_recv(
        &mut self,
        context: &mut Context<'_>,
    ) -> Poll<Result<Receiving, ConnectionErrorIncoming>> {
        let stream = ready!(self.one.as_mut().poll(context)).map_err(lost)?;
        self.one = accept_one(&self.opener.client);
        Poll::Ready(Ok(Receiving::new(stream)))
    }

    fn poll_accept_bidi(
        &mut self,
        context: &mut Context<'_>,
    ) -> Poll<Result<Both<B>, ConnectionErrorIncoming>> {
        let (send, receive) = ready!(self.both.as_mut().poll(context)).map_err(lost)?;
        self.both = accept_both(&self.opener.client);
        let stopped = send.stopped();
        self.stops.put(
            id(send.id()),
            Box::pin(async move {
                let _ = stopped.await;
            }),
        );
        let mut both = Both::new(send, receive);
        both.send.stops = Some(self.stops.clone());
        Poll::Ready(Ok(both))
    }

    fn opener(&self) -> Opener {
        Opener::new(self.opener.client.clone())
    }
}

impl<B: Buf> OpenStreams<B> for Connection {
    type BidiStream = Both<B>;
    type SendStream = Sending<B>;

    fn poll_open_bidi(
        &mut self,
        context: &mut Context<'_>,
    ) -> Poll<Result<Both<B>, StreamErrorIncoming>> {
        self.opener.poll_open_bidi(context)
    }

    fn poll_open_send(
        &mut self,
        context: &mut Context<'_>,
    ) -> Poll<Result<Sending<B>, StreamErrorIncoming>> {
        self.opener.poll_open_send(context)
    }

    fn close(&mut self, code: Code, reason: &[u8]) {
        self.opener.client.close(number(code.value()), reason);
    }
}

/// Opens streams to the client: of its own accord the server opens those `h3` needs, one way.
pub struct Opener {
    client: quinn::Connection,
    opening: Option<Later<Accepted<quinn::SendStream>>>,
}

impl Opener {
    fn new(client: quinn::Connection) -> Self {
        Self {
            client,
            opening: None,
        }
    }
}

impl<B: Buf> OpenStreams<B> for Opener {
    type BidiStream = Both<B>;
    type SendStream = Sending<B>;

    fn poll_open_bidi(
        &mut self,
        _context: &mut Context<'_>,
    ) -> Poll<Result<Both<B>, StreamErrorIncoming>> {
        Poll::Ready(Err(StreamErrorIncoming::Unknown(
            "only a client makes requests".into(),
        )))
    }

    fn poll_open_send(
        &mut self,
        context: &mut Context<'_>,
    ) -> Poll<Result<Sending<B>, StreamErrorIncoming>> {
        let opening = self.opening.get_or_insert_with(|| {
            let client = self.client.clone();
            Box::pin(async move { client.open_uni().await })
        });
        let opened = ready!(opening.as_mut().poll(context));
        self.opening = None;
        Poll::Ready(opened.map(Sending::new).map_err(lost_stream))
    }

    fn close(&mut self, code: Code, reason: &[u8]) {
        self.client.close(number(code.value()), reason);
    }
}

/// A stream both ways: a request and its reply.
pub struct Both<B: Buf> {
    send: Sending<B>,
    receive: Receiving,
}

impl<B: Buf> Both<B> {
    fn new(send: quinn::SendStream, receive: quinn::RecvStream) -> Self {
        Self {
            send: Sending::new(send),
            receive: Receiving::new(receive),
        }
    }
}

impl<B: Buf> BidiStream<B> for Both<B> {
    type SendStream = Sending<B>;
    type RecvStream = Receiving;

    fn split(self) -> (Sending<B>, Receiving) {
        (self.send, self.receive)
    }
}

impl<B: Buf> RecvStream for Both<B> {
    type Buf = Bytes;

    fn poll_data(
        &mut self,
        context: &mut Context<'_>,
    ) -> Poll<Result<Option<Bytes>, StreamErrorIncoming>> {
        self.receive.poll_data(context)
    }

    fn stop_sending(&mut self, code: u64) {
        self.receive.stop_sending(code);
    }

    fn recv_id(&self) -> StreamId {
        self.receive.recv_id()
    }
}

impl<B: Buf> SendStream<B> for Both<B> {
    fn poll_ready(&mut self, context: &mut Context<'_>) -> Poll<Result<(), StreamErrorIncoming>> {
        self.send.poll_ready(context)
    }

    fn send_data<T: Into<WriteBuf<B>>>(&mut self, data: T) -> Result<(), StreamErrorIncoming> {
        self.send.send_data(data)
    }

    fn poll_finish(&mut self, context: &mut Context<'_>) -> Poll<Result<(), StreamErrorIncoming>> {
        self.send.poll_finish(context)
    }

    fn reset(&mut self, code: u64) {
        self.send.reset(code);
    }

    fn send_id(&self) -> StreamId {
        self.send.send_id()
    }
}

/// The part of a stream a client sends on.
pub struct Receiving {
    stream: quinn::RecvStream,
    read: BytesMut,
}

impl Receiving {
    fn new(stream: quinn::RecvStream) -> Self {
        Self {
            stream,
            read: BytesMut::new(),
        }
    }
}

impl RecvStream for Receiving {
    type Buf = Bytes;

    fn poll_data(
        &mut self,
        context: &mut Context<'_>,
    ) -> Poll<Result<Option<Bytes>, StreamErrorIncoming>> {
        self.read.resize(PIECE, 0);
        let read = ready!(self.stream.poll_read(context, &mut self.read));
        let count = read.map_err(|error| match error {
            ReadError::Reset(code) => ended(code),
            ReadError::ConnectionLost(error) => lost_stream(error),
            other => StreamErrorIncoming::Unknown(Box::new(other)),
        })?;
        Poll::Ready(Ok((count > 0).then(|| self.read.split_to(count).freeze())))
    }

    fn stop_sending(&mut self, code: u64) {
        let _ = self.stream.stop(number(code)); // it may have ended
    }

    fn recv_id(&self) -> StreamId {
        id(self.stream.id())
    }
}

/// The part of a stream the server sends on.
pub struct Sending<B: Buf> {
    stream: quinn::SendStream,
    writing: Option<WriteBuf<B>>,
    stops: Option<Stops>,
}

impl<B: Buf> Sending<B> {
    fn new(stream: quinn::SendStream) -> Self {
        Self {
            stream,
            writing: None,
            stops: None,
        }
    }
}

impl<B: Buf> Drop for Sending<B> {
    fn drop(&mut self) {
        if let Some(stops) = &self.stops {
            stops.take(id(self.stream.id()));
        }
    }
}

impl<B: Buf> SendStream<B> for Sending<B> {
    fn poll_ready(&mut self, context: &mut Context<'_>) -> Poll<Result<(), StreamErrorIncoming>> {
        if let Some(data) = &mut self.writing {
            while data.has_remaining() {
                let written = Pin::new(&mut self.stream).poll_write(context, data.chunk());
                data.advance(ready!(written).map_err(|error| match error {
                    WriteError::Stopped(code) => ended(code),
                    WriteError::ConnectionLost(error) => lost_stream(error),
                    other => StreamErrorIncoming::Unknown(Box::new(other)),
                })?);
            }
        }
        self.writing = None;
        Poll::Ready(Ok(()))
    }

    fn send_data<T: Into<WriteBuf<B>>>(&mut self, data: T) -> Result<(), StreamErrorIncoming> {
        if self.writing.is_some() {
            return Err(StreamErrorIncoming::Unknown(
                "a piece is still on its way".into(),
            ));
        }
        self.writing = Some(data.into());
        Ok(())
    }

    fn poll_finish(&mut self, context: &mut Context<'_>) -> Poll<Result<(), StreamErrorIncoming>> {
        ready!(self.poll_ready(context))?;
        let ended = self.stream.finish();
        Poll::Ready(ended.map_err(|error| StreamErrorIncoming::Unknown(Box::new(error))))
    }

    fn reset(&mut self, code: u64) {
        let _ = self.stream.reset(number(code)); // it may have ended
    }

    fn send_id(&self) -> StreamId {
        id(self.stream.id())
    }
}

fn id(stream: quinn::StreamId) -> StreamId {
    StreamId::try_from(u64::from(stream)).expect("both take numbers below 2^62")
}

fn number(code: u64) -> VarInt {
    VarInt::from_u64(code).unwrap_or(VarInt::MAX)
}

fn ended(code: VarInt) -> StreamErrorIncoming {
    StreamErrorIncoming::StreamTerminated {
        error_code: code.into_inner(),
    }
}

fn lost(error: quinn::ConnectionError) -> ConnectionErrorIncoming {
    match error {
        quinn::ConnectionError::ApplicationClosed(close) => {
            ConnectionErrorIncoming::ApplicationClose {
                error_code: close.error_code.into_inner(),
            }
        }
        quinn::ConnectionError::ConnectionClosed(close) => {
            ConnectionErrorIncoming::ConnectionClosed {
                error_code: close.error_code.into(),
            }
        }
        quinn::ConnectionError::TimedOut => ConnectionErrorIncoming::Timeout,
        other => ConnectionErrorIncoming::Undefined(Arc::new(other)),
    }
}

fn lost_stream(error: quinn::ConnectionError) -> StreamErrorIncoming {
    StreamErrorIncoming::ConnectionErrorIncoming {
        connection_error: lost(error),
    }
}
