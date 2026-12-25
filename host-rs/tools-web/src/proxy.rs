//! The only way out of a sandbox: an HTTP proxy that reaches public addresses alone.
//!
//! What a download reaches is decided by pages and servers, so the programs that make it cannot be
//! trusted to stay off this PC, the home network or a cloud's metadata address. They run without a
//! network, and each connection they make arrives here first: the name is resolved once, `guard`
//! checks every address it leads to, and the connection goes to an address that was checked.
//!
//! HTTPS comes as `CONNECT host:port` and is carried unread. Plain HTTP comes as an absolute address
//! and goes on with `Connection: close`, one request for each connection. Every request needs the
//! credential of its own proxy, and all of them share one count of bytes. The reason in a refusal
//! says nothing of the address.
//!
//! A proxy may be given someone to ask about each host first. A shared server picks its site by the
//! name inside a tunnel and not by the address the tunnel was opened to, so that name is asked
//! about too, and nothing but TLS goes through a tunnel then.

use std::{
    borrow::Cow,
    collections::HashMap,
    io,
    net::SocketAddr,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, MutexGuard, PoisonError, Weak,
        atomic::{AtomicI64, AtomicU64, Ordering},
    },
};

use base64::{Engine as _, prelude::BASE64_STANDARD, prelude::BASE64_URL_SAFE_NO_PAD};
use rustls::server::Acceptor;
use subtle::ConstantTimeEq as _;
use tokio::{
    io::{AsyncRead, AsyncReadExt as _, AsyncWrite, AsyncWriteExt as _, copy, sink, split},
    net::{UnixListener, UnixStream},
    sync::{Semaphore, oneshot},
    task::{JoinHandle, JoinSet},
    time::{Instant, sleep, timeout},
};

use crate::{
    facts::{FACTS, ProxyLimits, plain, seconds},
    guard,
    wire::{Later, Stream, Wire},
};

const USER: &str = "jarvis";
const CHUNK: usize = 64 * 1024;
/// Bytes after which a meter is told of them. It learns of the rest at the end.
const TOLD: i64 = 16 * 1024 * 1024;
const LONGEST_HOST: usize = 253;
/// What a proxy takes off a request, next to the headers that are for it alone.
const HOP_HEADERS: [&str; 7] = [
    "connection",
    "host",
    "keep-alive",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "upgrade",
];
const CHALLENGE: &str = "Proxy-Authenticate: Basic realm=\"jarvis\"\r\n";

/// Asked about each host before it is looked up, and about the site a tunnel asks for inside.
pub trait Refuses: Send + Sync {
    /// Why nothing may reach the host.
    fn why<'a>(&'a self, host: &'a str) -> Later<'a, Option<String>>;
}

/// Counts what goes through, for whoever pays for it. It is asked with each piece, so it answers at once.
pub trait Meter: Send + Sync {
    /// Why no other connection may begin now. Without a reason the one that asks is counted.
    fn connects(&self) -> Option<String>;
    /// So many bytes went to the sites, and so many came from them.
    fn moved(&self, up: i64, down: i64);
    /// Why nothing more may go through.
    fn over(&self) -> Option<String>;
}

/// What a proxy lets through.
pub struct Rules {
    /// In all, counted both ways.
    pub bytes: i64,
    /// At once.
    pub connections: usize,
    pub refuses: Option<Arc<dyn Refuses>>,
    pub meter: Option<Arc<dyn Meter>>,
}

/// A proxy that listens until it is dropped, which ends every connection it carries.
pub struct Proxy {
    password: String,
    door: Weak<Door>,
    serving: JoinHandle<()>,
}

impl Proxy {
    /// Listens on a new Unix socket at `at`, in a folder that nobody else may enter, and lets
    /// `bytes` through in all, counted both ways.
    pub fn start(
        at: &Path,
        wire: Arc<dyn Wire>,
        networks: impl Into<PathBuf>,
        bytes: i64,
    ) -> io::Result<Self> {
        let rules = Rules {
            bytes,
            connections: FACTS.proxy.connections,
            refuses: None,
            meter: None,
        };
        Self::with(at, wire, networks, rules)
    }

    /// The same with rules of its own.
    pub fn with(
        at: &Path,
        wire: Arc<dyn Wire>,
        networks: impl Into<PathBuf>,
        rules: Rules,
    ) -> io::Result<Self> {
        let mut secret = [0; 24];
        getrandom::fill(&mut secret).map_err(io::Error::other)?;
        let password = BASE64_URL_SAFE_NO_PAD.encode(secret);
        let listener = UnixListener::bind(at)?;
        let limits = &FACTS.proxy;
        let door = Arc::new(Door {
            wire,
            networks: networks.into(),
            signed: format!(
                "Basic {}",
                BASE64_STANDARD.encode(format!("{USER}:{password}"))
            ),
            left: AtomicI64::new(rules.bytes),
            connections: rules.connections,
            refuses: rules.refuses,
            meter: rules.meter,
            untold: Default::default(),
            lookups: Arc::new(Semaphore::new(limits.lookups)),
            turned_away: Semaphore::new(limits.lingering),
            slots: Mutex::default(),
            limits,
        });
        Ok(Self {
            password,
            door: Arc::downgrade(&door),
            serving: tokio::spawn(door.serve(listener)),
        })
    }

    /// Whether all the bytes that it lets through are used up.
    pub fn is_spent(&self) -> bool {
        let door = self.door.upgrade();
        door.is_some_and(|door| door.left.load(Ordering::Relaxed) < 0)
    }

    /// What a program shows as its user name and password, `name:password`.
    pub fn credential(&self) -> String {
        format!("{USER}:{}", self.password)
    }

    /// Its address with the credential, where a program that finds it on `port` of its own
    /// loopback asks. Never on a command line, which others can read.
    pub fn url(&self, port: u16) -> String {
        format!("http://{}@127.0.0.1:{port}", self.credential())
    }
}

impl Drop for Proxy {
    fn drop(&mut self) {
        self.serving.abort(); // and with it the connections, which its `JoinSet` holds
    }
}

struct Door {
    wire: Arc<dyn Wire>,
    networks: PathBuf,
    signed: String,
    left: AtomicI64,
    connections: usize,
    refuses: Option<Arc<dyn Refuses>>,
    meter: Option<Arc<dyn Meter>>,
    /// The bytes to the sites and from them that the meter was not told of.
    untold: [AtomicI64; 2],
    /// Name lookups under way, those that outlive their request included.
    lookups: Arc<Semaphore>,
    /// Connections that stay open for a moment after they found no place.
    turned_away: Semaphore,
    slots: Mutex<Slots>,
    limits: &'static ProxyLimits,
}

/// Which way bytes go, as a place in `untold`.
#[derive(Clone, Copy)]
enum Way {
    Up,
    Down,
}

impl Drop for Door {
    fn drop(&mut self) {
        self.tells(1);
    }
}

/// The connections being served.
#[derive(Default)]
struct Slots {
    newest: u64,
    /// Those that have not shown the credential yet.
    pending: usize,
    signed: HashMap<u64, Carried>,
}

#[derive(Default)]
struct Carried {
    /// When it last moved a byte, once it carries any, and how to end it.
    moving: Option<(Arc<Moved>, oneshot::Sender<()>)>,
}

/// When a connection last moved a byte, in milliseconds after it began to carry.
struct Moved {
    began: Instant,
    at: AtomicU64,
}

impl Moved {
    fn new() -> Self {
        Self {
            began: Instant::now(),
            at: AtomicU64::new(0),
        }
    }

    fn now(&self) {
        let since = u64::try_from(self.began.elapsed().as_millis()).unwrap_or(u64::MAX);
        self.at.store(since, Ordering::Relaxed);
    }

    fn quiet(&self) -> std::time::Duration {
        let at = std::time::Duration::from_millis(self.at.load(Ordering::Relaxed));
        self.began.elapsed().saturating_sub(at)
    }
}

/// Holds one connection's place until it is dropped.
struct Slot<'a> {
    door: &'a Door,
    /// Its number, once it has shown the credential.
    signed: Option<u64>,
}

impl Slot<'_> {
    fn sign(&mut self) {
        let mut slots = self.door.slots();
        slots.pending -= 1;
        slots.newest += 1;
        let number = slots.newest;
        slots.signed.insert(number, Carried::default());
        self.signed = Some(number);
    }

    /// Notes that it begins to carry. The answer ends when its place is given to another.
    fn carries(&self, moved: &Arc<Moved>) -> oneshot::Receiver<()> {
        let (end, ended) = oneshot::channel();
        let number = self.signed.unwrap_or_default();
        if let Some(carried) = self.door.slots().signed.get_mut(&number) {
            carried.moving = Some((moved.clone(), end));
        }
        ended
    }
}

impl Drop for Slot<'_> {
    fn drop(&mut self) {
        let mut slots = self.door.slots();
        match self.signed {
            Some(number) => {
                slots.signed.remove(&number);
            }
            None => slots.pending -= 1,
        }
    }
}

/// What a request asks for: a tunnel, or a plain request with the head to send on.
#[derive(Debug, PartialEq, Eq)]
struct Wanted {
    host: String,
    port: u16,
    head: Option<Vec<u8>>,
}

type Refused = Cow<'static, str>;

impl Door {
    fn slots(&self) -> MutexGuard<'_, Slots> {
        self.slots.lock().unwrap_or_else(PoisonError::into_inner)
    }

    async fn serve(self: Arc<Self>, listener: UnixListener) {
        let mut carried = JoinSet::new();
        loop {
            let Ok((client, _)) = listener.accept().await else {
                // Out of file descriptors: some are free again soon.
                sleep(std::time::Duration::from_millis(50)).await;
                continue;
            };
            while carried.try_join_next().is_some() {}
            let door = self.clone();
            carried.spawn(async move { door.take(client).await });
        }
    }

    async fn take(&self, mut client: UnixStream) {
        let Some(slot) = self.admit() else {
            refuse(&mut client, "503 Service Unavailable", "", "").await;
            // Closed with its request unread, it would tell of an error and not of its answer.
            if let Ok(_place) = self.turned_away.try_acquire() {
                let _ = client.shutdown().await;
                let linger = seconds(self.limits.linger_s);
                let _ = timeout(linger, copy(&mut client, &mut sink())).await;
            }
            return;
        };
        self.answer(client, slot).await;
    }

    /// Finds a place for a connection. When all are taken, the one that was quiet the longest gives
    /// up its own: programs keep connections open for later use, and open new ones when they must.
    fn admit(&self) -> Option<Slot<'_>> {
        let mut slots = self.slots();
        if slots.pending >= self.limits.pending {
            return None;
        }
        if slots.pending + slots.signed.len() >= self.connections {
            let quiet = |carried: &Carried| Some(carried.moving.as_ref()?.0.quiet());
            let (number, longest) = slots
                .signed
                .iter()
                .filter_map(|(number, carried)| Some((*number, quiet(carried)?)))
                .max_by_key(|(_, quiet)| *quiet)?;
            if longest < seconds(self.limits.evict_quiet_s) {
                return None;
            }
            let (_, end) = slots.signed.remove(&number)?.moving?;
            let _ = end.send(());
        }
        slots.pending += 1;
        Some(Slot {
            door: self,
            signed: None,
        })
    }

    async fn answer(&self, mut client: UnixStream, mut slot: Slot<'_>) {
        let read = timeout(seconds(self.limits.head_s), self.head(&mut client)).await;
        let (head, rest) = match read.unwrap_or(Err(plain("proxy", "slow").into())) {
            Ok(read) => read,
            Err(why) => return refuse(&mut client, "403 Forbidden", "", &why).await,
        };
        if !self.is_signed(&head) {
            let status = "407 Proxy Authentication Required";
            return refuse(&mut client, status, CHALLENGE, "").await;
        }
        slot.sign();
        let opened = async {
            let wanted = wanted(&head)?;
            Ok::<_, Refused>((self.reach(&wanted).await?, wanted.head))
        };
        let (mut upstream, first) = match opened.await {
            Ok(opened) => opened,
            Err(why) => return refuse(&mut client, "403 Forbidden", "", &why).await,
        };
        let first = match first {
            Some(mut head) => {
                head.extend_from_slice(&rest);
                head
            }
            None => {
                let said = b"HTTP/1.1 200 Connection Established\r\n\r\n";
                if client.write_all(said).await.is_err() {
                    return;
                }
                match &self.refuses {
                    None => rest,
                    Some(refuses) => {
                        let idle = seconds(self.limits.idle_s);
                        let greeted = self.greeting(&mut client, rest, refuses.as_ref());
                        match timeout(idle, greeted).await {
                            Ok(Some(greeting)) => greeting,
                            Ok(None) | Err(_) => return,
                        }
                    }
                }
            }
        };
        let moved = Arc::new(Moved::new());
        let ended = slot.carries(&moved);
        let send = async {
            first.is_empty()
                || (self.spend(Way::Up, first.len()) && upstream.write_all(&first).await.is_ok())
        };
        if timeout(seconds(self.limits.idle_s), send).await != Ok(true) {
            return;
        }
        let ((from_client, to_client), (from_site, to_site)) = (split(client), split(upstream));
        tokio::select! {
            () = self.carry(Way::Up, from_client, to_site, &moved) => {}
            () = self.carry(Way::Down, from_site, to_client, &moved) => {}
            () = quiet_for(&moved, seconds(self.limits.idle_s)) => {}
            _ = ended => {}
        }
    }

    /// Holds a tunnel's first bytes back until its TLS greeting shows which site it asks for. None
    /// when that one stays shut, or this is no greeting. A name that is itself encrypted is not
    /// seen here.
    async fn greeting(
        &self,
        client: &mut UnixStream,
        mut held: Vec<u8>,
        refuses: &dyn Refuses,
    ) -> Option<Vec<u8>> {
        let mut acceptor = Acceptor::default();
        let mut read = 0;
        loop {
            while read < held.len() {
                read += acceptor.read_tls(&mut &held[read..]).ok()?;
                let Some(greeted) = acceptor.accept().ok()? else {
                    continue;
                };
                let site = greeted.client_hello().server_name().map(str::to_owned);
                let why = match &site {
                    Some(site) => refuses.why(site).await,
                    None => None,
                };
                return why.is_none().then_some(held);
            }
            if held.len() > self.limits.head_bytes {
                return None;
            }
            let mut chunk = (&mut *client).take(CHUNK as u64);
            if chunk.read_buf(&mut held).await.ok()? == 0 {
                return None;
            }
        }
    }

    /// Reads a request up to its empty line, and what came after it.
    async fn head(&self, client: &mut UnixStream) -> Result<(Vec<u8>, Vec<u8>), Refused> {
        const END: &[u8] = b"\r\n\r\n";
        let mut read = Vec::new();
        while read.len() < self.limits.head_bytes {
            let before = read.len();
            let mut chunk = client.take(CHUNK as u64);
            match chunk.read_buf(&mut read).await {
                Ok(1..) => {}
                Ok(0) | Err(_) => return Err(plain("proxy", "closed").into()),
            }
            let from = before.saturating_sub(END.len() - 1);
            let Some(at) = read[from..].windows(END.len()).position(|some| some == END) else {
                continue;
            };
            let after = from + at + END.len();
            if after > self.limits.head_bytes {
                break;
            }
            let rest = read.split_off(after);
            read.truncate(from + at);
            return Ok((read, rest));
        }
        Err("the request head is too long".into())
    }

    fn is_signed(&self, head: &[u8]) -> bool {
        let mut signed = false;
        for line in lines(head).skip(1) {
            let (name, value) = halves(line, b':');
            if name
                .trim_ascii()
                .eq_ignore_ascii_case(b"proxy-authorization")
            {
                signed |= bool::from(value.trim_ascii().ct_eq(self.signed.as_bytes()));
            }
        }
        signed
    }

    /// Connects to the first address of the host that answers, all of them checked before.
    async fn reach(&self, to: &Wanted) -> Result<Box<dyn Stream>, Refused> {
        if let Some(refuses) = &self.refuses
            && let Some(why) = refuses.why(&to.host).await
        {
            return Err(why.into());
        }
        if let Some(why) = self.meter.as_ref().and_then(|meter| meter.connects()) {
            return Err(why.into());
        }
        guard::check_port(to.port).map_err(|_| "not a public web address")?;
        let turn = self.lookups.clone().try_acquire_owned();
        let turn = turn.map_err(|_| "too many names are being looked up")?;
        let (wire, host, port) = (self.wire.clone(), to.host.clone(), to.port);
        // The system's lookup cannot be called off, so its turn lasts until it is really over.
        let lookup = tokio::spawn(async move {
            let found = wire.resolve(&host, port).await;
            drop(turn);
            found
        });
        let found = timeout(seconds(FACTS.limits.name_s), lookup).await;
        let Ok(Ok(Ok(addresses))) = found else {
            return Err("the name leads nowhere".into());
        };
        guard::check(to.port, &addresses, &self.networks)
            .map_err(|_| "not a public web address")?;
        for address in addresses {
            let open = self.wire.open(SocketAddr::new(address, to.port), None);
            if let Ok(Ok(opened)) = timeout(seconds(FACTS.limits.connect_s), open).await {
                return Ok(opened.stream);
            }
        }
        Err("the site did not answer".into())
    }

    /// Takes `count` from the bytes all connections may still move. False when they may not be moved.
    fn spend(&self, way: Way, count: usize) -> bool {
        let count = i64::try_from(count).unwrap_or(i64::MAX);
        if self.left.fetch_sub(count, Ordering::Relaxed) < count {
            return false;
        }
        let Some(meter) = &self.meter else {
            return true;
        };
        if meter.over().is_some() {
            return false;
        }
        self.untold[way as usize].fetch_add(count, Ordering::Relaxed);
        self.tells(TOLD);
        true
    }

    /// Tells the meter what went through, once it is at least so much.
    fn tells(&self, least: i64) {
        let Some(meter) = &self.meter else {
            return;
        };
        let all: i64 = self
            .untold
            .iter()
            .map(|it| it.load(Ordering::Relaxed))
            .sum();
        if all >= least {
            let [up, down] = self
                .untold
                .each_ref()
                .map(|it| it.swap(0, Ordering::Relaxed));
            meter.moved(up, down);
        }
    }

    async fn carry(
        &self,
        way: Way,
        mut from: impl AsyncRead + Unpin,
        mut to: impl AsyncWrite + Unpin,
        moved: &Moved,
    ) {
        let mut chunk = vec![0; CHUNK];
        loop {
            let Ok(count @ 1..) = from.read(&mut chunk).await else {
                return;
            };
            if !self.spend(way, count) || to.write_all(&chunk[..count]).await.is_err() {
                return;
            }
            if to.flush().await.is_err() {
                return;
            }
            moved.now();
        }
    }
}

async fn quiet_for(moved: &Moved, limit: std::time::Duration) {
    while let Some(left @ 1..) = limit.checked_sub(moved.quiet()).map(|left| left.as_nanos()) {
        sleep(std::time::Duration::from_nanos(
            u64::try_from(left).unwrap_or(u64::MAX),
        ))
        .await;
    }
}

async fn refuse(client: &mut UnixStream, status: &str, header: &str, why: &str) {
    let said = format!(
        "HTTP/1.1 {status}\r\nConnection: close\r\nContent-Type: text/plain\r\n{header}\
         Content-Length: {}\r\n\r\n{why}",
        why.len()
    );
    // It may have gone, or never read: nothing waits for it.
    let _ = timeout(
        std::time::Duration::from_millis(500),
        client.write_all(said.as_bytes()),
    )
    .await;
}

fn lines(head: &[u8]) -> impl Iterator<Item = &[u8]> {
    let mut left = Some(head);
    std::iter::from_fn(move || {
        let head = left?;
        let end = head.windows(2).position(|some| some == b"\r\n");
        left = end.map(|end| &head[end + 2..]);
        Some(end.map_or(head, |end| &head[..end]))
    })
}

/// What stands before the first `at`, and what after it.
fn halves(line: &[u8], at: u8) -> (&[u8], &[u8]) {
    match line.iter().position(|byte| *byte == at) {
        Some(found) => (&line[..found], &line[found + 1..]),
        None => (line, &[]),
    }
}

/// Reads what a request head asks for. One that two servers could read in two ways is refused.
fn wanted(head: &[u8]) -> Result<Wanted, Refused> {
    let odd = |line: &[u8]| {
        matches!(line.first(), None | Some(b' ' | b'\t'))
            || line.contains(&b'\r')
            || line.contains(&b'\n')
    };
    if lines(head).any(odd) {
        return Err(plain("proxy", "folded").into());
    }
    let mut rest = lines(head);
    let words: Vec<&[u8]> = rest
        .next()
        .unwrap_or_default()
        .split(|byte| *byte == b' ')
        .collect();
    let [method, target, version] = words[..] else {
        return Err("not an HTTP/1 request".into());
    };
    if !version.starts_with(b"HTTP/1.") {
        return Err("not an HTTP/1 request".into());
    }
    if !target.iter().all(u8::is_ascii_graphic) {
        return Err("the address is not ASCII".into());
    }
    let target = str::from_utf8(target).map_err(|_| "the address is not ASCII")?;
    if method == b"CONNECT" {
        let (host, port) = place(target, None)?;
        return Ok(Wanted {
            host,
            port,
            head: None,
        });
    }
    let after = match target.split_at_checked(7) {
        Some((scheme, after)) if scheme.eq_ignore_ascii_case("http://") => after,
        _ => return Err(plain("proxy", "scheme").into()),
    };
    let after = after.split_once('#').map_or(after, |(asked, _)| asked);
    let (site, path) = after.split_at(after.find(['/', '?']).unwrap_or(after.len()));
    let (host, port) = place(site, Some(80))?;
    let mut sent = method.to_vec();
    sent.push(b' ');
    if !path.starts_with('/') {
        sent.push(b'/');
    }
    sent.extend_from_slice(path.as_bytes());
    sent.push(b' ');
    sent.extend_from_slice(version);
    sent.extend_from_slice(format!("\r\nHost: {site}\r\n").as_bytes());
    for line in rest {
        let name = halves(line, b':').0.trim_ascii();
        if HOP_HEADERS
            .iter()
            .any(|hop| name.eq_ignore_ascii_case(hop.as_bytes()))
        {
            continue;
        }
        sent.extend_from_slice(line);
        sent.extend_from_slice(b"\r\n");
    }
    sent.extend_from_slice(b"Connection: close\r\n\r\n");
    Ok(Wanted {
        host,
        port,
        head: Some(sent),
    })
}

/// Reads `host:port` or `[address]:port`, and nothing else.
fn place(text: &str, usual: Option<u16>) -> Result<(String, u16), Refused> {
    const NOT: &str = "not a host and port";
    let (host, port) = if let Some(inside) = text.strip_prefix('[') {
        let (host, after) = inside.split_once(']').ok_or(NOT)?;
        host.parse::<std::net::Ipv6Addr>().map_err(|_| NOT)?;
        (host, after)
    } else {
        let host = text.find(':').map_or(text, |at| &text[..at]);
        (host, &text[host.len()..])
    };
    let port = match (port.strip_prefix(':'), usual) {
        (None | Some(""), Some(usual)) if port.is_empty() || port == ":" => usual,
        (Some(digits), _)
            if digits.len() <= 5 && digits.bytes().all(|byte| byte.is_ascii_digit()) =>
        {
            digits.parse().map_err(|_| NOT)?
        }
        _ => return Err(NOT.into()),
    };
    if host.is_empty() || port == 0 || host.contains(['/', '?', '#', '@', '[', ']']) {
        return Err(NOT.into());
    }
    if host.len() > LONGEST_HOST {
        return Err("not a host name".into());
    }
    Ok((host.to_ascii_lowercase(), port))
}
