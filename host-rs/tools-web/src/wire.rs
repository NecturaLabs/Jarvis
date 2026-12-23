//! Opening connections: names, TCP, TLS and how long each may stay silent.

use std::{
    future::Future,
    io,
    net::{IpAddr, SocketAddr},
    path::Path,
    pin::Pin,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    task::{Context, Poll, ready},
    time::Duration,
};

use rustls::{
    ClientConfig, RootCertStore,
    client::Resumption,
    pki_types::{
        CertificateDer, ServerName,
        pem::{self, PemObject as _},
    },
};
use tokio::{
    io::{AsyncRead, AsyncWrite, ReadBuf},
    net::TcpStream,
    time::{Instant, Sleep, sleep},
};
use tokio_rustls::TlsConnector;

pub type Later<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// What a connection carries its bytes over.
pub trait Stream: AsyncRead + AsyncWrite + Send + Unpin {}
impl<S: AsyncRead + AsyncWrite + Send + Unpin> Stream for S {}

pub struct Opened {
    pub stream: Box<dyn Stream>,
    /// Whether the two sides chose HTTP/2.
    pub http2: bool,
}

/// The site a TLS connection must prove to be, and whether to offer HTTP/2.
#[derive(Clone, Copy)]
pub struct Secure<'a> {
    pub name: &'a str,
    pub http2: bool,
}

/// How this program reaches the network. It decides nothing: `client` checks every address between
/// the two calls.
pub trait Wire: Send + Sync {
    fn resolve<'a>(&'a self, host: &'a str, port: u16) -> Later<'a, io::Result<Vec<IpAddr>>>;

    fn open<'a>(
        &'a self,
        address: SocketAddr,
        secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>>;
}

/// The system's resolver and sockets. No proxy is used, whatever the environment says.
pub struct System {
    either: TlsConnector,
    http1: TlsConnector,
}

/// The certificates in a PEM file, without those that cannot be read.
///
/// # Errors
///
/// The file itself cannot be read to its end.
pub fn certificates(file: &Path) -> Result<Vec<CertificateDer<'static>>, pem::Error> {
    let read = CertificateDer::pem_file_iter(file)?;
    read.filter(|found| matches!(found, Ok(_) | Err(pem::Error::Io(_))))
        .collect()
}

/// The certificate authorities in a PEM file. What is wrong with it is said without its name.
///
/// The system's file is made of what many put there: one that is of no use is left out, and trusts
/// nobody.
///
/// # Errors
///
/// None of them can be used.
pub fn authorities(file: &Path) -> Result<RootCertStore, &'static str> {
    let mut roots = RootCertStore::empty();
    let found = certificates(file).map_err(|_| "no certificate authorities")?;
    roots.add_parsable_certificates(found);
    if roots.is_empty() {
        return Err("no certificate authorities");
    }
    Ok(roots)
}

impl System {
    /// Trusts the certificate authorities in `roots` and no others.
    pub fn new(roots: RootCertStore) -> Result<Self, rustls::Error> {
        let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
        let mut either = ClientConfig::builder_with_provider(provider)
            .with_safe_default_protocol_versions()?
            .with_root_certificates(roots)
            .with_no_client_auth();
        // A site resumed in one conversation would answer sooner in another, and could link the two.
        either.resumption = Resumption::disabled();
        let mut http1 = either.clone();
        either.alpn_protocols = vec![b"http/1.1".to_vec(), b"h2".to_vec()];
        http1.alpn_protocols = vec![b"http/1.1".to_vec()];
        Ok(Self {
            either: Arc::new(either).into(),
            http1: Arc::new(http1).into(),
        })
    }

    /// Makes a TLS connection over an open one.
    pub async fn secure(&self, stream: Box<dyn Stream>, to: Secure<'_>) -> io::Result<Opened> {
        let connector = if to.http2 { &self.either } else { &self.http1 };
        let name = ServerName::try_from(to.name.to_owned()).map_err(io::Error::other)?;
        let stream = connector.connect(name, stream).await?;
        let http2 = stream.get_ref().1.alpn_protocol() == Some(b"h2");
        Ok(Opened {
            stream: Box::new(stream),
            http2,
        })
    }
}

impl Wire for System {
    fn resolve<'a>(&'a self, host: &'a str, port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async move {
            let found = tokio::net::lookup_host((host, port)).await?;
            Ok(found.map(|address| address.ip()).collect())
        })
    }

    fn open<'a>(
        &'a self,
        address: SocketAddr,
        secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        Box::pin(async move {
            let stream = TcpStream::connect(address).await?;
            stream.set_nodelay(true)?;
            let stream: Box<dyn Stream> = Box::new(stream);
            match secure {
                Some(to) => self.secure(stream, to).await,
                None => Ok(Opened {
                    stream,
                    http2: false,
                }),
            }
        })
    }
}

/// The answers a connection still owes. Only then is its silence an error.
#[derive(Clone, Default)]
pub struct Owed(Arc<Mutex<Debt>>);

#[derive(Default)]
struct Debt {
    answers: usize,
    /// When the first of them was asked for.
    since: Option<Instant>,
}

impl Owed {
    pub fn one_more(&self) {
        let mut debt = self.debt();
        debt.answers += 1;
        debt.since.get_or_insert_with(Instant::now);
    }

    pub fn one_less(&self) {
        let mut debt = self.debt();
        debt.answers = debt.answers.saturating_sub(1);
        if debt.answers == 0 {
            debt.since = None;
        }
    }

    fn debt(&self) -> MutexGuard<'_, Debt> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }
}

/// A connection that fails when an answer is owed and nothing arrives for `silence`.
pub struct Watched {
    stream: Box<dyn Stream>,
    owed: Owed,
    silence: Duration,
    timer: Pin<Box<Sleep>>,
}

impl Watched {
    pub fn new(stream: Box<dyn Stream>, owed: Owed, silence: Duration) -> Self {
        Self {
            stream,
            owed,
            silence,
            timer: Box::pin(sleep(silence)),
        }
    }

    fn moved(&mut self) {
        let until = Instant::now() + self.silence;
        self.timer.as_mut().reset(until);
    }

    fn silent(&mut self, cx: &mut Context<'_>) -> Poll<io::Error> {
        loop {
            ready!(self.timer.as_mut().poll(cx));
            let Some(since) = self.owed.debt().since else {
                return Poll::Pending; // nobody waits
            };
            // The connection may have rested before it was asked: that silence does not count.
            let until = since + self.silence;
            if until <= Instant::now() {
                return Poll::Ready(io::ErrorKind::TimedOut.into());
            }
            self.timer.as_mut().reset(until);
        }
    }
}

impl AsyncRead for Watched {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buffer: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        if let Poll::Ready(read) = Pin::new(&mut self.stream).poll_read(cx, buffer) {
            self.moved();
            return Poll::Ready(read);
        }
        self.silent(cx).map(Err)
    }
}

impl AsyncWrite for Watched {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        bytes: &[u8],
    ) -> Poll<io::Result<usize>> {
        if let Poll::Ready(written) = Pin::new(&mut self.stream).poll_write(cx, bytes) {
            self.moved();
            // Asked once so that this task wakes when the time is up, whoever reads next.
            let _ = self.timer.as_mut().poll(cx);
            return Poll::Ready(written);
        }
        self.silent(cx).map(Err)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_flush(cx)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_shutdown(cx)
    }
}
