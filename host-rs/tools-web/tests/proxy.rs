//! The proxy of a download, asked over its socket, with a network in memory behind it. The requests
//! and what becomes of them are the ones Python's proxy is held to (`contracts/cases/web_proxy.json`).
//! A `rust` in a case is where this proxy does otherwise: it sends an address on as it was asked
//! for, and refuses one with a control character in it.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    collections::HashMap,
    io,
    net::{IpAddr, SocketAddr},
    path::PathBuf,
    sync::{
        Arc, Mutex,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_tools_web::{
    facts::FACTS,
    proxy::Proxy,
    wire::{Later, Opened, Secure, Wire},
};
use serde_json::Value;
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _, duplex},
    net::UnixStream,
    time::timeout,
};

const PLENTY: i64 = 1_000_000;
const SOON: Duration = Duration::from_secs(5);

/// What the sites behind the proxy do with a connection.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Site {
    /// Keeps what it is sent, answers 204 and ends.
    Answers,
    /// Sends back whatever it is sent.
    Echoes,
    /// Sends this many bytes and ends.
    Pours(usize),
}

struct Net {
    names: HashMap<String, Vec<IpAddr>>,
    site: Site,
    /// Addresses where nobody answers.
    dead: Vec<IpAddr>,
    /// Whether a name is never found.
    lost: bool,
    lookups: AtomicUsize,
    reached: Mutex<Vec<String>>,
    sent: Arc<Mutex<Vec<u8>>>,
}

impl Wire for Net {
    fn resolve<'a>(&'a self, host: &'a str, _port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async move {
            self.lookups.fetch_add(1, Ordering::Relaxed);
            if self.lost {
                std::future::pending::<()>().await;
            }
            if let Some(found) = self.names.get(host) {
                return Ok(found.clone());
            }
            let address = host.parse().map_err(|_| io::ErrorKind::NotFound)?;
            Ok(vec![address])
        })
    }

    fn open<'a>(
        &'a self,
        address: SocketAddr,
        _secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        Box::pin(async move {
            self.reached.lock().unwrap().push(address.to_string());
            if self.dead.contains(&address.ip()) {
                return Err(io::ErrorKind::ConnectionRefused.into());
            }
            let (ours, mut theirs) = duplex(1 << 16);
            let (site, sent) = (self.site, self.sent.clone());
            tokio::spawn(async move {
                let mut chunk = vec![0; 1 << 16];
                while let Ok(count @ 1..) = theirs.read(&mut chunk).await {
                    sent.lock().unwrap().extend_from_slice(&chunk[..count]);
                    let said = match site {
                        Site::Answers => b"HTTP/1.1 204 No Content\r\n\r\n".to_vec(),
                        Site::Echoes => chunk[..count].to_vec(),
                        Site::Pours(many) => vec![b'x'; many],
                    };
                    let _ = theirs.write_all(&said).await;
                    if site != Site::Echoes {
                        return;
                    }
                }
            });
            Ok(Opened {
                stream: Box::new(ours),
                http2: false,
            })
        })
    }
}

/// A proxy with its folder, which goes with it.
struct Way {
    proxy: Option<Proxy>,
    net: Arc<Net>,
    folder: PathBuf,
}

impl Drop for Way {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.folder);
    }
}

fn cases() -> Value {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../contracts/cases/web_proxy.json"
    );
    serde_json::from_str(&std::fs::read_to_string(path).unwrap()).unwrap()
}

fn net(site: Site) -> Net {
    Net {
        names: serde_json::from_value(cases()["names"].clone()).unwrap(),
        site,
        dead: Vec::new(),
        lost: false,
        lookups: AtomicUsize::new(0),
        reached: Mutex::default(),
        sent: Arc::default(),
    }
}

impl Way {
    fn new(net: Net, bytes: i64) -> Self {
        static MADE: AtomicUsize = AtomicUsize::new(0);
        let number = MADE.fetch_add(1, Ordering::Relaxed);
        let folder =
            std::env::temp_dir().join(format!("jarvis-proxy-{}-{number}", std::process::id()));
        std::fs::create_dir_all(&folder).unwrap();
        for name in ["route", "fib_trie"] {
            std::fs::write(folder.join(name), "").unwrap();
        }
        let net = Arc::new(net);
        let proxy = Proxy::start(&folder.join("s"), net.clone(), folder.clone(), bytes).unwrap();
        Self {
            proxy: Some(proxy),
            net,
            folder,
        }
    }

    /// The header that shows its credential.
    fn signature(&self) -> String {
        let url = self.proxy.as_ref().unwrap().url(3128);
        let credential = url.strip_prefix("http://").unwrap();
        let credential = credential.strip_suffix("@127.0.0.1:3128").unwrap();
        let signed = BASE64_STANDARD.encode(credential);
        format!("Proxy-Authorization: Basic {signed}\r\n")
    }

    async fn connect(&self) -> UnixStream {
        UnixStream::connect(self.folder.join("s")).await.unwrap()
    }

    /// Sends a request with the credential and returns what comes first.
    async fn ask(&self, request: &str) -> (UnixStream, String) {
        let (line, rest) = request.split_once("\r\n").unwrap();
        let signed = format!("{line}\r\n{}{rest}", self.signature());
        let mut client = self.connect().await;
        // A case holds each byte as one character.
        let bytes: Vec<u8> = signed.chars().map(|c| u8::try_from(c).unwrap()).collect();
        client.write_all(&bytes).await.unwrap();
        let said = first(&mut client).await;
        (client, said)
    }

    async fn tunnel(&self) -> UnixStream {
        let (client, said) = self.ask("CONNECT site.example:443 HTTP/1.1\r\n\r\n").await;
        assert!(said.starts_with("HTTP/1.1 200 "), "{said}");
        client
    }
}

async fn first(client: &mut UnixStream) -> String {
    let mut chunk = vec![0; 1 << 16];
    let read = timeout(SOON, client.read(&mut chunk)).await;
    let count = read.expect("an answer in time").unwrap_or_default();
    String::from_utf8(chunk[..count].to_vec()).unwrap()
}

/// Whether the other side has ended the connection.
async fn is_over(client: &mut UnixStream) -> bool {
    first(client).await.is_empty()
}

#[tokio::test]
async fn a_request_goes_where_the_case_says() {
    for case in cases()["requests"].as_array().unwrap() {
        let asked = case["asked"].as_str().unwrap();
        let expected = case.get("rust").unwrap_or(case);
        let way = Way::new(net(Site::Answers), PLENTY);

        let (mut client, said) = way.ask(asked).await;

        let reached: Vec<String> =
            serde_json::from_value(expected["reached"].clone()).unwrap_or_default();
        assert_eq!(*way.net.reached.lock().unwrap(), reached, "{asked}");
        let status = |status: u64| said.starts_with(&format!("HTTP/1.1 {status} "));
        if let Some(refused) = expected["status"].as_u64() {
            assert!(status(refused), "{asked}: {said}");
        } else if expected["tunnel"] == true {
            assert!(status(200), "{asked}: {said}");
            client.write_all(b"\x16hello").await.unwrap();
            assert!(first(&mut client).await.starts_with("HTTP/1.1 204 "));
            assert_eq!(*way.net.sent.lock().unwrap(), b"\x16hello");
        } else {
            assert!(status(204), "{asked}: {said}");
            let sent = way.net.sent.lock().unwrap().clone();
            let sent: String = sent.into_iter().map(char::from).collect();
            assert_eq!(sent, expected["sent"], "{asked}");
        }
    }
}

#[tokio::test]
async fn a_request_without_the_credential_reaches_nothing() {
    let way = Way::new(net(Site::Answers), PLENTY);
    let another = Way::new(net(Site::Answers), PLENTY);

    for header in [
        String::new(),
        "Proxy-Authorization: Basic eA==\r\n".into(),
        "Proxy-Authorization: Bearer x\r\n".into(),
        another.signature(),
    ] {
        let mut client = way.connect().await;
        let request = format!("CONNECT site.example:443 HTTP/1.1\r\n{header}\r\n");
        client.write_all(request.as_bytes()).await.unwrap();

        let said = first(&mut client).await;

        assert!(said.starts_with("HTTP/1.1 407 "), "{said}");
        assert!(said.contains("Proxy-Authenticate: Basic realm=\"jarvis\"\r\n"));
        assert!(is_over(&mut client).await);
    }
    assert_eq!(way.net.lookups.load(Ordering::Relaxed), 0);
}

#[tokio::test]
async fn the_next_address_is_tried_when_one_is_dead() {
    let mut net = net(Site::Echoes);
    net.dead.push("93.184.215.14".parse().unwrap());
    let way = Way::new(net, PLENTY);

    let (_client, said) = way.ask("CONNECT two.example:443 HTTP/1.1\r\n\r\n").await;
    assert!(said.starts_with("HTTP/1.1 200 "), "{said}");
    let (_client, said) = way.ask("CONNECT site.example:443 HTTP/1.1\r\n\r\n").await;
    assert!(said.starts_with("HTTP/1.1 403 "), "{said}");
    assert!(!said.contains("site.example"), "{said}");
}

#[tokio::test]
async fn all_connections_share_one_count_of_bytes() {
    let way = Way::new(net(Site::Echoes), 1000);
    let (mut one, mut two) = (way.tunnel().await, way.tunnel().await);

    one.write_all(&[b'a'; 300]).await.unwrap(); // 600 with its echo
    assert_eq!(first(&mut one).await.len(), 300);
    two.write_all(&[b'b'; 300]).await.unwrap(); // its echo is over the 1000
    assert!(is_over(&mut two).await);
    one.write_all(b"c").await.unwrap();
    assert!(is_over(&mut one).await);

    let way = Way::new(net(Site::Pours(5000)), 1000);
    let (_client, said) = way.ask("GET http://site.example/ HTTP/1.1\r\n\r\n").await;
    assert!(said.is_empty());
}

#[tokio::test]
async fn a_head_has_one_length_and_one_deadline() {
    let way = Way::new(net(Site::Answers), PLENTY);
    let longest = FACTS.proxy.head_bytes;
    let start = format!(
        "POST http://site.example/ HTTP/1.1\r\n{}X: ",
        way.signature()
    );
    for (over, status) in [(0, "204"), (1, "403")] {
        let filler = "a".repeat(longest - start.len() - 4 + over);
        let mut client = way.connect().await;
        let request = format!("{start}{filler}\r\n\r\nbody");
        client.write_all(request.as_bytes()).await.unwrap();
        let said = first(&mut client).await;
        assert!(said.starts_with(&format!("HTTP/1.1 {status} ")), "{said}");
    }

    let began = tokio::time::Instant::now();
    let mut slow = way.connect().await;
    let trickle = async {
        while slow.write_all(b"G").await.is_ok() {
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    };
    assert!(timeout(SOON, trickle).await.is_ok());
    assert!(began.elapsed().as_secs_f64() >= FACTS.proxy.head_s);
}

#[tokio::test]
async fn connections_that_show_nothing_have_few_places() {
    let way = Way::new(net(Site::Echoes), PLENTY);
    let mut waiting = Vec::new();
    for _ in 0..FACTS.proxy.pending {
        waiting.push(way.connect().await);
    }
    // It has asked before the proxy looks at it, and still reads the whole answer.
    let mut late = std::os::unix::net::UnixStream::connect(way.folder.join("s")).unwrap();
    std::io::Write::write_all(&mut late, b"CONNECT site.example:443 HTTP/1.1\r\n\r\n").unwrap();
    late.set_nonblocking(true).unwrap();
    let mut said = String::new();
    let mut late = UnixStream::from_std(late).unwrap();
    late.read_to_string(&mut said).await.unwrap();
    assert!(said.starts_with("HTTP/1.1 503 "), "{said}");

    waiting.pop(); // it gives up its place
    let mut served = false;
    for _ in 0..50 {
        let (_client, said) = way.ask("CONNECT site.example:443 HTTP/1.1\r\n\r\n").await;
        served = said.starts_with("HTTP/1.1 200 ");
        if served {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert!(served);
}

#[tokio::test]
async fn at_the_limit_the_connection_quiet_the_longest_makes_room() {
    let way = Way::new(net(Site::Echoes), PLENTY);
    let mut open = Vec::new();
    for _ in 0..FACTS.proxy.connections {
        open.push(way.tunnel().await);
    }
    let (_client, said) = way.ask("CONNECT site.example:443 HTTP/1.1\r\n\r\n").await;
    assert!(said.starts_with("HTTP/1.1 503 "), "all are in use: {said}");

    tokio::time::sleep(Duration::from_secs_f64(FACTS.proxy.evict_quiet_s + 0.2)).await;
    for (at, client) in open.iter_mut().enumerate() {
        if at != 5 {
            client.write_all(b"x").await.unwrap();
            assert_eq!(first(client).await, "x");
        }
    }
    let _new = way.tunnel().await;

    assert!(is_over(&mut open[5]).await);
    open[6].write_all(b"y").await.unwrap();
    assert_eq!(first(&mut open[6]).await, "y");
}

#[tokio::test]
async fn names_that_are_never_found_take_a_bounded_number_of_lookups() {
    let mut net = net(Site::Echoes);
    net.lost = true;
    let way = Way::new(net, PLENTY);
    let signature = way.signature();
    let mut waiting = Vec::new();
    for at in 1..=FACTS.proxy.lookups {
        let mut client = way.connect().await;
        let request = format!("CONNECT site.example:443 HTTP/1.1\r\n{signature}\r\n");
        client.write_all(request.as_bytes()).await.unwrap();
        waiting.push(client);
        while way.net.lookups.load(Ordering::Relaxed) < at {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    }

    let (_client, said) = way.ask("CONNECT site.example:443 HTTP/1.1\r\n\r\n").await;

    assert!(said.starts_with("HTTP/1.1 403 "), "{said}");
    assert_eq!(way.net.lookups.load(Ordering::Relaxed), FACTS.proxy.lookups);
}

#[tokio::test]
async fn the_end_of_a_proxy_ends_what_it_carries() {
    let mut way = Way::new(net(Site::Echoes), PLENTY);
    let mut open = way.tunnel().await;

    way.proxy = None;

    assert!(is_over(&mut open).await);
    assert!(UnixStream::connect(way.folder.join("s")).await.is_err());
}
