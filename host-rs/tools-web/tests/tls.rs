//! Encrypted connections, over a network in memory with certificates made for the test.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    io,
    net::{IpAddr, SocketAddr},
    sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use base64::{Engine as _, prelude::BASE64_STANDARD};
use bytes::Bytes;
use http_body_util::Full;
use hyper::{Request, Response, body::Incoming, service::service_fn};
use hyper_util::rt::{TokioExecutor, TokioIo};
use jarvis_tools_web::{
    Session, Web,
    page::Gate,
    wire::{Later, Opened, Secure, System, Wire, authorities},
};
use rcgen::{CertificateParams, CertifiedIssuer, IsCa, KeyPair};
use rustls::{HandshakeKind, RootCertStore, ServerConfig, pki_types::PrivateKeyDer};
use serde_json::{Value, json};
use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _, duplex};
use tokio_rustls::TlsAcceptor;

/// What a site does with a new connection.
#[derive(Clone)]
enum Site {
    /// Speaks HTTP over TLS, with these protocols.
    Speaks(Arc<ServerConfig>, Challenge),
    /// Sends these bytes and ends, whatever it is told.
    Says(&'static [u8]),
}

/// Whether HTTP/2 is answered with 403, as sites do that take it for a bot's.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Challenge {
    No,
    Http2,
}

struct Net {
    system: System,
    site: Site,
    /// The HTTP version of each request, and whether it kept its connection.
    asked: Arc<Mutex<Vec<String>>>,
    seen: Arc<Seen>,
}

/// What the site sees of the connections made to it.
#[derive(Default)]
struct Seen {
    opened: AtomicUsize,
    closed: AtomicUsize,
    resumed: AtomicUsize,
}

impl Wire for Net {
    fn resolve<'a>(&'a self, _host: &'a str, _port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async { Ok(vec![IpAddr::from([1, 1, 1, 1])]) })
    }

    fn open<'a>(
        &'a self,
        _address: SocketAddr,
        secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        Box::pin(async move {
            self.seen.opened.fetch_add(1, Ordering::Relaxed);
            let (ours, theirs) = duplex(1 << 16);
            let (site, asked, seen) = (self.site.clone(), self.asked.clone(), self.seen.clone());
            tokio::spawn(async move {
                serve(theirs, site, asked, &seen).await;
                seen.closed.fetch_add(1, Ordering::Relaxed);
            });
            self.system.secure(Box::new(ours), secure.unwrap()).await
        })
    }
}

async fn serve(
    mut stream: tokio::io::DuplexStream,
    site: Site,
    asked: Arc<Mutex<Vec<String>>>,
    seen: &Seen,
) {
    let (config, challenge) = match site {
        Site::Speaks(config, challenge) => (config, challenge),
        Site::Says(bytes) => {
            let _ = stream.read_u8().await;
            let _ = stream.write_all(bytes).await;
            return;
        }
    };
    let Ok(stream) = TlsAcceptor::from(config).accept(stream).await else {
        return;
    };
    if stream.get_ref().1.handshake_kind() == Some(HandshakeKind::Resumed) {
        seen.resumed.fetch_add(1, Ordering::Relaxed);
    }
    let http2 = stream.get_ref().1.alpn_protocol() == Some(b"h2");
    let answer = service_fn(move |request: Request<Incoming>| {
        let to = request.uri().to_string();
        let line = format!("{:?} {to}", request.version());
        asked.lock().unwrap().push(line);
        let refused = http2 && challenge == Challenge::Http2;
        let status = if refused { 403 } else { 200 };
        let answer = Response::builder()
            .status(status)
            .header("content-type", "text/plain")
            .body(Full::new(Bytes::from_static(b"hello")));
        async move { answer }
    });
    let io = TokioIo::new(stream);
    if http2 {
        let builder = hyper::server::conn::http2::Builder::new(TokioExecutor::new());
        let _ = builder.serve_connection(io, answer).await;
    } else {
        let builder = hyper::server::conn::http1::Builder::new();
        let _ = builder.serve_connection(io, answer).await;
    }
}

/// A certificate for `name` from an authority of the test's own, and that authority's.
fn certified(
    name: &str,
    change: impl FnOnce(&mut CertificateParams),
) -> (ServerConfig, RootCertStore) {
    let mut authority = CertificateParams::new(Vec::new()).unwrap();
    authority.is_ca = IsCa::Ca(rcgen::BasicConstraints::Unconstrained);
    let authority = CertifiedIssuer::self_signed(authority, KeyPair::generate().unwrap()).unwrap();
    let key = KeyPair::generate().unwrap();
    let mut params = CertificateParams::new(vec![name.to_owned()]).unwrap();
    change(&mut params);
    let certificate = params.signed_by(&key, &authority).unwrap();
    let mut roots = RootCertStore::empty();
    roots.add(authority.der().clone()).unwrap();
    let provider = Arc::new(rustls::crypto::aws_lc_rs::default_provider());
    let server = ServerConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .unwrap()
        .with_no_client_auth()
        .with_single_cert(
            vec![certificate.der().clone()],
            PrivateKeyDer::Pkcs8(key.serialize_der().into()),
        )
        .unwrap();
    (server, roots)
}

/// One whose key nobody has.
const AUTHORITY: &str = include_str!("authority.crt");
/// Well written, but no certificate.
const OTHER: &str = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n";
const UNREADABLE: &str = "-----BEGIN CERTIFICATE-----\n!\n-----END CERTIFICATE-----\n";

#[test]
fn an_authority_of_no_use_is_left_out_and_the_others_count() {
    let folder = std::env::temp_dir().join(format!("jarvis-authorities-{}", std::process::id()));
    std::fs::create_dir_all(&folder).unwrap();
    let file = folder.join("cert.pem");
    let used = |pem: &str| {
        std::fs::write(&file, pem).unwrap();
        authorities(&file).map(|roots| roots.len())
    };
    assert_eq!(used(AUTHORITY), Ok(1));
    for useless in [OTHER, UNREADABLE] {
        assert_eq!(used(&format!("{useless}{AUTHORITY}{useless}")), Ok(1));
        assert_eq!(used(useless), Err("no certificate authorities"));
    }
    assert_eq!(used(""), Err("no certificate authorities"));
    assert!(authorities(&folder).is_err());
    std::fs::remove_dir_all(&folder).unwrap();
    assert!(authorities(&file).is_err());
}

struct Any;

impl Gate for Any {
    fn may_open<'a>(&'a self, _address: &'a str) -> Later<'a, bool> {
        Box::pin(async { true })
    }
}

struct Read {
    said: Value,
    asked: Vec<String>,
    seen: Arc<Seen>,
    /// Keeps the client while a test waits.
    _web: Web,
}

impl Read {
    fn connections(&self) -> usize {
        self.seen.opened.load(Ordering::Relaxed)
    }
}

async fn read_twice(site: Site, roots: RootCertStore) -> Read {
    let session = Session::default();
    read_two(site, roots, Duration::ZERO, [&session, &session]).await
}

/// Reads two pages of one site with `rest` between them, each in its conversation, and returns the
/// second answer and all that was asked.
async fn read_two(site: Site, roots: RootCertStore, rest: Duration, by: [&Session; 2]) -> Read {
    let (asked, seen) = (Arc::default(), Arc::<Seen>::default());
    let net = Net {
        system: System::new(roots).unwrap(),
        site,
        asked: Arc::clone(&asked),
        seen: Arc::clone(&seen),
    };
    let networks = std::env::temp_dir().join(format!("jarvis-tls-{}", std::process::id()));
    std::fs::create_dir_all(&networks).unwrap();
    for name in ["route", "fib_trie"] {
        std::fs::write(networks.join(name), "").unwrap();
    }
    let web = Web::new(Arc::new(net), networks);
    let mut said = Value::Null;
    for (path, session) in ["one", "two"].into_iter().zip(by) {
        if path == "two" {
            tokio::time::sleep(rest).await;
        }
        let args = json!({"url": format!("https://site.example/{path}"), "limit": 1000});
        said = web
            .call(session, "fetch", args, &Value::Null, &Any)
            .await
            .unwrap();
    }
    let asked = asked.lock().unwrap().clone();
    Read {
        said,
        asked,
        seen,
        _web: web,
    }
}

fn text(read: &Read) -> String {
    let data = read.said["data"].as_str().unwrap_or_default();
    String::from_utf8(BASE64_STANDARD.decode(data).unwrap()).unwrap()
}

#[tokio::test]
async fn a_site_with_http_2_is_read_over_it() {
    let (mut server, roots) = certified("site.example", |_| {});
    server.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    let read = read_twice(Site::Speaks(server.into(), Challenge::No), roots).await;
    assert_eq!(text(&read), "hello");
    let asked = [
        "HTTP/2.0 https://site.example/one",
        "HTTP/2.0 https://site.example/two",
    ];
    assert_eq!(read.asked, asked);
}

#[tokio::test]
async fn a_site_without_it_is_read_over_http_1_1() {
    let (server, roots) = certified("site.example", |_| {});
    let read = read_twice(Site::Speaks(server.into(), Challenge::No), roots).await;
    assert_eq!(text(&read), "hello");
    assert_eq!(read.asked, ["HTTP/1.1 /one", "HTTP/1.1 /two"]);
}

/// A connection may rest for longer than an answer may take, and is then used again.
#[tokio::test(start_paused = true)]
async fn a_connection_that_rested_answers_the_next_request() {
    for protocol in [&b"h2"[..], b"http/1.1"] {
        for rest in [9, 11, 25] {
            let (mut server, roots) = certified("site.example", |_| {});
            server.alpn_protocols = vec![protocol.to_vec()];
            let site = Site::Speaks(server.into(), Challenge::No);
            let session = Session::default();
            let rested = Duration::from_secs(rest);
            let read = read_two(site, roots, rested, [&session, &session]).await;
            assert_eq!(text(&read), "hello", "after {rest} s: {}", read.said);
            assert_eq!(read.connections(), 1, "after {rest} s");
        }
    }
}

#[tokio::test]
async fn a_site_that_refuses_http_2_is_remembered_as_one() {
    let (mut server, roots) = certified("site.example", |_| {});
    server.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    let read = read_twice(Site::Speaks(server.into(), Challenge::Http2), roots).await;
    assert_eq!(text(&read), "hello");
    let asked = [
        "HTTP/2.0 https://site.example/one",
        "HTTP/1.1 /one",
        "HTTP/1.1 /two",
    ];
    assert_eq!(read.asked, asked);
}

/// Testers' research goes through the same program as the owner's.
#[tokio::test]
async fn a_conversation_cannot_tell_which_sites_another_has_read() {
    let (mut server, roots) = certified("site.example", |_| {});
    server.alpn_protocols = vec![b"h2".to_vec(), b"http/1.1".to_vec()];
    let site = Site::Speaks(server.into(), Challenge::Http2);
    let by = [&Session::default(), &Session::default()];
    let read = read_two(site, roots, Duration::ZERO, by).await;
    let asked = [
        "HTTP/2.0 https://site.example/one",
        "HTTP/1.1 /one",
        "HTTP/2.0 https://site.example/two",
        "HTTP/1.1 /two",
    ];
    assert_eq!(read.asked, asked);
    assert_eq!(read.connections(), 4);
    let resumed = read.seen.resumed.load(Ordering::Relaxed);
    assert_eq!(resumed, 0, "a shorter handshake tells it as well");
}

#[tokio::test(start_paused = true)]
async fn a_connection_nobody_uses_is_closed() {
    for protocol in [&b"h2"[..], b"http/1.1"] {
        let (mut server, roots) = certified("site.example", |_| {});
        server.alpn_protocols = vec![protocol.to_vec()];
        let site = Site::Speaks(server.into(), Challenge::No);
        let session = Session::default();
        let read = read_two(site, roots, Duration::ZERO, [&session, &session]).await;
        assert_eq!(read.seen.closed.load(Ordering::Relaxed), 0);
        tokio::time::sleep(Duration::from_secs(31)).await;
        assert_eq!(read.seen.closed.load(Ordering::Relaxed), 1);
    }
}

async fn assert_not_trusted(server: ServerConfig, roots: RootCertStore) {
    let read = read_twice(Site::Speaks(server.into(), Challenge::No), roots).await;
    assert_eq!(read.said["text"], "that site can't be reached from here");
    assert_eq!(read.said["no_shared_tls"], false, "Python must not try it");
    assert!(read.asked.is_empty(), "nothing is asked: {:?}", read.asked);
}

#[tokio::test]
async fn a_certificate_for_another_name_is_refused() {
    let (server, roots) = certified("other.example", |_| {});
    assert_not_trusted(server, roots).await;
}

#[tokio::test]
async fn a_certificate_from_an_unknown_authority_is_refused() {
    let (server, _) = certified("site.example", |_| {});
    let (_, roots) = certified("site.example", |_| {});
    assert_not_trusted(server, roots).await;
}

#[tokio::test]
async fn a_certificate_that_has_run_out_is_refused() {
    let (server, roots) = certified("site.example", |params| {
        params.not_before = rcgen::date_time_ymd(2020, 1, 1);
        params.not_after = rcgen::date_time_ymd(2021, 1, 1);
    });
    assert_not_trusted(server, roots).await;
}

#[tokio::test]
async fn a_site_with_older_encryption_is_left_to_python() {
    // A fatal `handshake_failure`: the site knows none of the ciphers offered.
    let site = Site::Says(&[0x15, 3, 3, 0, 2, 2, 40]);
    let read = read_twice(site, RootCertStore::empty()).await;
    assert_eq!(read.said["no_shared_tls"], true);
}

#[tokio::test]
async fn a_site_that_speaks_no_tls_is_not_reached() {
    let site = Site::Says(b"HTTP/1.1 400 Bad Request\r\n\r\n");
    let read = read_twice(site, RootCertStore::empty()).await;
    assert_eq!(read.said["text"], "that site can't be reached from here");
    assert_eq!(read.said["no_shared_tls"], false);
}
