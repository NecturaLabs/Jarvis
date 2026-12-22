//! HTTPS: HTTP/2 and HTTP/1.1 over TCP, and HTTP/3 over QUIC on the same port.

use std::{
    future::poll_fn,
    io,
    net::UdpSocket,
    pin::Pin,
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    task::{Context, Poll},
    time::Duration,
};

use anyhow::Context as _;
use bytes::{Buf, Bytes};
use h2::{Reason, RecvStream, SendStream, server::SendResponse};
use h3::error::Code;
use http::Response;
use quinn::crypto::rustls::QuicServerConfig;
use rustls::{
    ServerConfig,
    pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
};
use tokio::{
    io::{AsyncRead, AsyncWrite, ReadBuf},
    net::{TcpListener, TcpStream},
    sync::Semaphore,
    task::JoinSet,
    time::{Instant, timeout},
};
use tokio_rustls::{LazyConfigAcceptor, server::TlsStream};

use crate::{
    door::Door,
    head::ReplyHead,
    link::Certificate,
    plain::{self, STALL},
    quic,
    streams::{self, Answer, Body, Fault},
    told::{self, Full, Via},
};

const STREAMS: u32 = 32;
/// HTTP/3 lets a client open more, and each one past `STREAMS` is answered with 503.
const QUIC_STREAMS: u32 = 128;
/// Over TCP, and as many again over QUIC.
const CONNECTIONS: usize = 64;
const HANDSHAKE: Duration = Duration::from_secs(60);
const IDLE: Duration = Duration::from_secs(60);
const REQUEST_HEAD: Duration = Duration::from_secs(10);
const LARGEST_HEADERS: u32 = 64 * 1024;
/// What the server keeps of replies on one connection until the client says they arrived.
const UNACKNOWLEDGED: u64 = 2 * 1024 * 1024;
/// What a client may send on one connection before the Python server has taken it.
const UNREAD: u32 = 1024 * 1024;

pub struct Tls {
    /// With HTTP/2 offered, and for a client that asks only for protocols unknown here, without.
    known: Arc<ServerConfig>,
    unnamed: Arc<ServerConfig>,
    quic: Arc<ServerConfig>,
}

impl Tls {
    pub fn load(files: &Certificate) -> anyhow::Result<Self> {
        let chain = CertificateDer::pem_file_iter(&files.chain)
            .and_then(Iterator::collect::<Result<Vec<_>, _>>)
            .context("could not read the certificate")?;
        let key = PrivateKeyDer::from_pem_file(&files.key).context("could not read its key")?;
        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        let unnamed = ServerConfig::builder_with_provider(provider)
            .with_protocol_versions(&[&rustls::version::TLS13, &rustls::version::TLS12])?
            .with_no_client_auth()
            .with_single_cert(chain, key)
            .context("the certificate and its key do not go together")?;
        let offering = |protocols: &[&[u8]]| {
            let mut config = unnamed.clone();
            config.alpn_protocols = protocols.iter().map(|name| name.to_vec()).collect();
            Arc::new(config)
        };
        Ok(Self {
            known: offering(&[b"h2", b"http/1.1"]),
            quic: offering(&[b"h3"]),
            unnamed: Arc::new(unnamed),
        })
    }

    pub fn quic(&self, socket: UdpSocket) -> anyhow::Result<quinn::Endpoint> {
        let crypto = QuicServerConfig::try_from(Arc::clone(&self.quic))?;
        let mut config = quinn::ServerConfig::with_crypto(Arc::new(crypto));
        let mut transport = quinn::TransportConfig::default();
        transport
            .max_idle_timeout(Some(IDLE.try_into()?))
            .max_concurrent_bidi_streams(QUIC_STREAMS.into())
            .stream_receive_window(UNREAD.into())
            .receive_window(UNREAD.into())
            .send_window(UNACKNOWLEDGED);
        config.transport_config(Arc::new(transport));
        socket.set_nonblocking(true)?;
        let runtime = Arc::new(quinn::TokioRuntime);
        let defaults = quinn::EndpointConfig::default();
        Ok(quinn::Endpoint::new(
            defaults,
            Some(config),
            socket,
            runtime,
        )?)
    }

    async fn greet(&self, client: TcpStream) -> io::Result<TlsStream<TcpStream>> {
        let greeting = LazyConfigAcceptor::new(rustls::server::Acceptor::default(), client).await?;
        let strange = greeting.client_hello().alpn().is_some_and(|mut names| {
            !names.any(|name| self.known.alpn_protocols.iter().any(|known| known == name))
        });
        let config = if strange { &self.unnamed } else { &self.known };
        greeting.into_stream(Arc::clone(config)).await
    }
}

/// Serves HTTPS over TCP until the task ends.
pub async fn accept(listener: TcpListener, tls: Tls, door: Arc<Door>) {
    let tls = Arc::new(tls);
    let slots = Arc::new(Semaphore::new(CONNECTIONS));
    loop {
        let client = plain::next(&listener).await;
        let (tls, door, slots) = (Arc::clone(&tls), Arc::clone(&door), Arc::clone(&slots));
        tokio::spawn(async move {
            let Ok(Ok(client)) = timeout(HANDSHAKE, tls.greet(client)).await else {
                return;
            };
            let Ok(_slot) = slots.try_acquire() else {
                told::full(Full::Http2);
                return; // the connection closes
            };
            if client.get_ref().1.alpn_protocol() == Some(b"h2") {
                let _ = http2(client, door).await;
            } else {
                let _ = plain::serve(client, &door).await;
            }
        });
    }
}

async fn http2(client: TlsStream<TcpStream>, door: Arc<Door>) -> Result<(), h2::Error> {
    let began = Instant::now();
    let moved = Arc::new(AtomicU64::new(0));
    let watched = Watched {
        inner: client,
        began,
        moved: Arc::clone(&moved),
    };
    let serve = async {
        let mut connection = h2::server::Builder::new()
            .max_concurrent_streams(STREAMS)
            .max_header_list_size(LARGEST_HEADERS)
            .handshake::<_, Bytes>(watched)
            .await?;
        let mut requests = JoinSet::new(); // dropped with the connection, and every request with it
        while let Some(request) = connection.accept().await {
            let (request, respond) = request?;
            let door = Arc::clone(&door);
            requests.spawn(async move {
                let (request, body) = request.into_parts();
                let answer = Http2Answer {
                    respond,
                    stream: None,
                };
                let _ = streams::serve(&request, Http2Body(body), answer, &door, Via::Http2).await;
            });
            while requests.try_join_next().is_some() {}
        }
        Ok(())
    };
    tokio::select! {
        ended = serve => ended,
        () = idle(began, &moved) => Ok(()),
    }
}

/// Returns once nothing has moved on a connection for `IDLE`: `moved` holds when something last
/// did, in milliseconds since it `began`.
async fn idle(began: Instant, moved: &AtomicU64) {
    loop {
        let since = Duration::from_millis(moved.load(Ordering::Relaxed));
        let left = IDLE.saturating_sub(began.elapsed().saturating_sub(since));
        if left.is_zero() {
            return;
        }
        tokio::time::sleep(left).await;
    }
}

struct Http2Body(RecvStream);

impl Body for Http2Body {
    async fn next(&mut self) -> io::Result<Option<Bytes>> {
        let Some(piece) = self.0.data().await else {
            return Ok(None);
        };
        let piece = piece.map_err(io::Error::other)?;
        let taken = self.0.flow_control().release_capacity(piece.len());
        taken.map_err(io::Error::other)?;
        Ok(Some(piece))
    }
}

struct Http2Answer {
    respond: SendResponse<Bytes>,
    stream: Option<SendStream<Bytes>>,
}

impl Http2Answer {
    fn stream(&mut self) -> io::Result<&mut SendStream<Bytes>> {
        self.stream
            .as_mut()
            .ok_or_else(|| io::ErrorKind::NotConnected.into())
    }
}

impl Answer for Http2Answer {
    async fn head(&mut self, reply: ReplyHead, last: bool) -> io::Result<()> {
        let sent = self.respond.send_response(response(reply), last);
        self.stream = Some(sent.map_err(io::Error::other)?);
        Ok(())
    }

    async fn piece(&mut self, mut piece: Bytes) -> io::Result<()> {
        let stream = self.stream()?;
        while piece.has_remaining() {
            stream.reserve_capacity(piece.len());
            let room = timeout(STALL, poll_fn(|context| stream.poll_capacity(context)))
                .await?
                .ok_or(io::ErrorKind::ConnectionReset)?
                .map_err(io::Error::other)?;
            let part = piece.split_to(room.min(piece.len()));
            stream.send_data(part, false).map_err(io::Error::other)?;
        }
        Ok(())
    }

    async fn end(&mut self) -> io::Result<()> {
        let ended = self.stream()?.send_data(Bytes::new(), true);
        ended.map_err(io::Error::other)
    }

    fn cut(&mut self, whose: Fault) {
        let reason = match whose {
            Fault::Client => Reason::PROTOCOL_ERROR,
            Fault::Server => Reason::INTERNAL_ERROR,
        };
        match &mut self.stream {
            Some(stream) => stream.send_reset(reason),
            None => self.respond.send_reset(reason),
        }
    }

    async fn unwanted(&mut self) {
        // Either a reset by the client, or an error that means the connection is gone.
        let _ = poll_fn(|context| match &mut self.stream {
            Some(stream) => stream.poll_reset(context),
            None => self.respond.poll_reset(context),
        })
        .await;
    }
}

fn response(reply: ReplyHead) -> Response<()> {
    let mut response = Response::new(());
    *response.status_mut() = reply.status;
    *response.headers_mut() = reply.headers;
    response
}

/// Serves HTTP/3 until the task ends.
pub async fn accept_quic(endpoint: quinn::Endpoint, door: Arc<Door>) {
    let slots = Arc::new(Semaphore::new(CONNECTIONS));
    while let Some(incoming) = endpoint.accept().await {
        // A client first shows that it receives at the address it writes from.
        if !incoming.remote_address_validated() {
            let _ = incoming.retry();
            continue;
        }
        let Ok(slot) = Arc::clone(&slots).try_acquire_owned() else {
            told::full(Full::Http3);
            incoming.refuse(); // the client goes on over TCP
            continue;
        };
        let door = Arc::clone(&door);
        tokio::spawn(async move {
            let _slot = slot;
            if let Ok(connection) = incoming.await {
                let _ = http3(connection, door).await;
            }
        });
    }
}

type Http3Connection = h3::server::Connection<quic::Connection, Bytes>;
type Http3Send = h3::server::RequestStream<quic::Sending<Bytes>, Bytes>;
type Http3Receive = h3::server::RequestStream<quic::Receiving, Bytes>;

async fn http3(
    client: quinn::Connection,
    door: Arc<Door>,
) -> Result<(), h3::error::ConnectionError> {
    let (client, stops) = quic::Connection::new(client);
    let mut connection: Http3Connection = h3::server::builder()
        .max_field_section_size(LARGEST_HEADERS.into())
        .send_grease(false)
        .build(client)
        .await?;
    let slots = Arc::new(Semaphore::new(STREAMS as usize));
    let mut requests = JoinSet::new();
    while let Some(request) = connection.accept().await? {
        let (door, slots, stops) = (Arc::clone(&door), Arc::clone(&slots), stops.clone());
        requests.spawn(async move {
            let asked = timeout(REQUEST_HEAD, request.resolve_request()).await;
            let Ok(Ok((request, stream))) = asked else {
                return;
            };
            let (send, receive) = stream.split();
            let Some(stop) = stops.take(send.send_id()) else {
                return;
            };
            let mut answer = Http3Answer {
                stream: send,
                stop,
                stopped: false,
            };
            let Ok(_slot) = slots.try_acquire() else {
                told::full(Full::Http3Streams);
                let full = ReplyHead::empty(http::StatusCode::SERVICE_UNAVAILABLE);
                let _ = answer.head(full, true).await;
                return;
            };
            let (request, ()) = request.into_parts();
            let _ = streams::serve(&request, Http3Body(receive), answer, &door, Via::Http3).await;
        });
        while requests.try_join_next().is_some() {}
    }
    Ok(())
}

struct Http3Body(Http3Receive);

impl Body for Http3Body {
    async fn next(&mut self) -> io::Result<Option<Bytes>> {
        let piece = self.0.recv_data().await.map_err(io::Error::other)?;
        Ok(piece.map(|mut piece| piece.copy_to_bytes(piece.remaining())))
    }
}

struct Http3Answer {
    stream: Http3Send,
    stop: quic::Stop,
    stopped: bool,
}

impl Answer for Http3Answer {
    async fn head(&mut self, reply: ReplyHead, last: bool) -> io::Result<()> {
        let sent = self.stream.send_response(response(reply)).await;
        sent.map_err(io::Error::other)?;
        if last { self.end().await } else { Ok(()) }
    }

    async fn piece(&mut self, piece: Bytes) -> io::Result<()> {
        if self.stopped {
            return Err(io::ErrorKind::ConnectionReset.into());
        }
        tokio::select! {
            sent = timeout(STALL, self.stream.send_data(piece)) => sent?.map_err(io::Error::other),
            () = &mut self.stop => {
                self.stopped = true;
                Err(io::ErrorKind::ConnectionReset.into())
            }
        }
    }

    async fn end(&mut self) -> io::Result<()> {
        timeout(STALL, self.stream.finish())
            .await?
            .map_err(io::Error::other)
    }

    fn cut(&mut self, whose: Fault) {
        self.stream.stop_stream(match whose {
            Fault::Client => Code::H3_MESSAGE_ERROR,
            Fault::Server => Code::H3_INTERNAL_ERROR,
        });
    }

    async fn unwanted(&mut self) {
        if !self.stopped {
            (&mut self.stop).await;
            self.stopped = true;
        }
    }
}

/// A connection that notes when bytes last moved on it, either way.
struct Watched<S> {
    inner: S,
    began: Instant,
    moved: Arc<AtomicU64>,
}

impl<S> Watched<S> {
    fn note(&self) {
        let now = u64::try_from(self.began.elapsed().as_millis()).unwrap_or(u64::MAX);
        self.moved.store(now, Ordering::Relaxed);
    }
}

impl<S: AsyncRead + Unpin> AsyncRead for Watched<S> {
    fn poll_read(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        into: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        let before = into.filled().len();
        let read = Pin::new(&mut self.inner).poll_read(context, into);
        if into.filled().len() > before {
            self.note();
        }
        read
    }
}

impl<S: AsyncWrite + Unpin> AsyncWrite for Watched<S> {
    fn poll_write(
        mut self: Pin<&mut Self>,
        context: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        let written = Pin::new(&mut self.inner).poll_write(context, bytes);
        if matches!(written, Poll::Ready(Ok(1..))) {
            self.note();
        }
        written
    }

    fn poll_flush(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.inner).poll_flush(context)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.inner).poll_shutdown(context)
    }
}

#[cfg(test)]
mod tests {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    use super::*;

    #[tokio::test(start_paused = true)]
    async fn a_connection_is_idle_a_minute_after_bytes_last_moved_either_way() {
        let began = Instant::now();
        let moved = Arc::new(AtomicU64::new(0));
        let (inner, mut client) = tokio::io::duplex(64);
        let mut watched = Watched {
            inner,
            began,
            moved: Arc::clone(&moved),
        };
        let waiting = tokio::spawn(async move {
            idle(began, &moved).await;
            began.elapsed()
        });
        tokio::time::sleep(Duration::from_secs(40)).await;
        client.write_all(b"a").await.unwrap();
        watched.read_u8().await.unwrap();
        tokio::time::sleep(Duration::from_secs(50)).await;
        watched.write_all(b"b").await.unwrap();
        assert_eq!(waiting.await.unwrap().as_secs(), 150);
    }
}
