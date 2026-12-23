//! An HTTP client that reaches only what `guard` allows, checked at every connection.
//!
//! It never follows a redirect, undoes a compression or reads a proxy setting.

use std::{
    collections::VecDeque,
    error::Error as _,
    io,
    net::{IpAddr, SocketAddr},
    path::{Path, PathBuf},
    sync::{Arc, Mutex, PoisonError},
    time::Duration,
};

use bytes::Bytes;
use http::{HeaderMap, HeaderValue, Method, Request, StatusCode, header};
use http_body_util::{BodyExt as _, Full};
use hyper::{
    body::Incoming,
    client::conn::{http1, http2},
};
use hyper_util::rt::{TokioExecutor, TokioIo};
use jarvis_system::until::Until;
use tokio::time::{Instant, sleep, timeout};

use crate::{
    address::Target,
    facts::{FACTS, seconds},
    guard::{self, Refusal},
    wire::{Opened, Owed, Secure, Watched, Wire},
};

/// Why there is no answer.
#[derive(Debug)]
pub enum Trouble {
    /// The guard refused the destination. Nothing was sent.
    Refused(Refusal),
    /// No connection, or none that proves to be the site.
    Unreachable,
    /// The site and this program share no way to encrypt. Python's TLS library knows a few more.
    NoSharedTls,
    Slow,
    Unreadable,
}

/// Which destinations a request may have.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Reach {
    Public,
    /// The search service: any port of this PC and nothing else.
    ThisPc,
    /// A service whose address is written in the code, wherever its name leads.
    Service,
}

/// What is asked, and how long each part may take.
#[derive(Clone, Copy)]
pub struct Manner {
    pub reach: Reach,
    pub connect: Duration,
    pub silence: Duration,
}

impl Manner {
    pub fn public() -> Self {
        Self {
            reach: Reach::Public,
            connect: seconds(FACTS.limits.connect_s),
            silence: seconds(FACTS.limits.read_s),
        }
    }
}

const KEPT: usize = 4; // connections that wait for another request
const KEPT_FOR: Duration = Duration::from_secs(30);
const HEADERS: usize = 1000;
const HEADER_BYTES: u32 = 65_536;

type Body = Full<Bytes>;

/// One request to a target.
pub struct Ask<'a> {
    pub method: Method,
    pub target: &'a Target,
    /// They go out in their order, after the ones every request has.
    pub headers: &'a HeaderMap,
    pub body: Bytes,
    /// Nothing is sent after this. `None` is for what changes nothing.
    pub until: Option<Until>,
}

impl Ask<'_> {
    fn is_late(&self) -> bool {
        self.until.is_some_and(Until::is_over)
    }
}

/// Why there is no answer, and whether the request may have reached the site.
#[derive(Debug)]
pub struct Unanswered {
    pub trouble: Trouble,
    pub sent: bool,
}

impl Unanswered {
    fn unsent(trouble: Trouble) -> Self {
        Self {
            trouble,
            sent: false,
        }
    }
}

#[derive(Clone, PartialEq, Eq)]
struct Place {
    host: String,
    port: u16,
    secure: bool,
    http2: bool,
    reach: Reach,
}

enum Sender {
    One(http1::SendRequest<Body>),
    Two(http2::SendRequest<Body>),
}

struct Connection {
    place: Place,
    sender: Sender,
    owed: Owed,
    since: Instant,
}

impl Connection {
    fn is_fresh(&self) -> bool {
        self.since.elapsed() < KEPT_FOR
            && match &self.sender {
                Sender::One(sender) => !sender.is_closed(),
                Sender::Two(sender) => !sender.is_closed(),
            }
    }
}

#[derive(Clone)]
pub struct Client {
    wire: Arc<dyn Wire>,
    networks: Arc<Path>,
    kept: Kept,
}

/// What a client keeps from one request to the next. Two conversations that shared it could tell
/// from the time an answer takes which sites the other had read.
#[derive(Clone, Default)]
pub struct Kept {
    idle: Arc<Mutex<Vec<Connection>>>,
    /// Sites that refuse a request over HTTP/2 and answer it over HTTP/1.1, the newest last.
    plain: Arc<Mutex<VecDeque<String>>>,
}

/// The start of an answer. Its body is read with `chunk`.
pub struct Answer {
    pub status: StatusCode,
    pub headers: HeaderMap,
    body: Incoming,
    connection: Option<Connection>,
    owed: Owed,
    idle: Arc<Mutex<Vec<Connection>>>,
}

impl Client {
    /// Uses `wire` for connections and reads this PC's own networks from `networks`.
    pub fn new(wire: Arc<dyn Wire>, networks: impl Into<PathBuf>) -> Self {
        Self {
            wire,
            networks: networks.into().into(),
            kept: Kept::default(),
        }
    }

    /// The same client with the connections of `kept` alone.
    #[must_use]
    pub fn keeping(&self, kept: &Kept) -> Self {
        Self {
            kept: kept.clone(),
            ..self.clone()
        }
    }

    /// Asks for `target`. `headers` go out in their order, after the ones every request has.
    pub async fn get(
        &self,
        target: &Target,
        headers: &HeaderMap,
        manner: Manner,
    ) -> Result<Answer, Trouble> {
        let ask = Ask {
            method: Method::GET,
            target,
            headers,
            body: Bytes::new(),
            until: None,
        };
        let plain = !target.secure || lock(&self.kept.plain).contains(&target.host);
        let answer = self.ask(&ask, manner, !plain).await;
        let answer = answer.map_err(|failed| failed.trouble)?;
        if plain || answer.status != StatusCode::FORBIDDEN {
            return Ok(answer);
        }
        // Some sites answer a client that offers HTTP/2 with a check for bots, and the same request
        // over HTTP/1.1 with the page (measured 2026-12-09).
        drop(answer);
        let answer = self.ask(&ask, manner, false).await;
        let answer = answer.map_err(|failed| failed.trouble)?;
        if answer.status != StatusCode::FORBIDDEN {
            let mut plain = lock(&self.kept.plain);
            plain.retain(|host| *host != target.host);
            plain.push_back(target.host.clone());
            if plain.len() > FACTS.limits.plain_hosts {
                plain.pop_front();
            }
        }
        Ok(answer)
    }

    /// Makes one request, once: it is sent again only when a kept connection had closed before any
    /// of it left.
    pub async fn ask(
        &self,
        ask: &Ask<'_>,
        manner: Manner,
        http2: bool,
    ) -> Result<Answer, Unanswered> {
        let target = ask.target;
        let place = Place {
            host: target.host.clone(),
            port: target.port,
            secure: target.secure,
            http2: http2 && target.secure,
            reach: manner.reach,
        };
        while !ask.is_late()
            && let Some(kept) = self.kept(&place)
        {
            match self.send(kept, ask).await {
                Err(None) => {} // it had closed before the request left: take another
                Err(Some(trouble)) => {
                    return Err(Unanswered {
                        trouble,
                        sent: true,
                    });
                }
                Ok(answer) => return Ok(answer),
            }
        }
        if ask.is_late() {
            return Err(Unanswered::unsent(Trouble::Slow));
        }
        let new = self
            .connect(place, manner)
            .await
            .map_err(Unanswered::unsent)?;
        self.send(new, ask).await.map_err(|trouble| match trouble {
            Some(trouble) => Unanswered {
                trouble,
                sent: true,
            },
            None => Unanswered::unsent(Trouble::Unreadable),
        })
    }

    fn kept(&self, place: &Place) -> Option<Connection> {
        let mut idle = lock(&self.kept.idle);
        idle.retain(Connection::is_fresh);
        let at = idle.iter().rposition(|kept| kept.place == *place)?;
        Some(idle.swap_remove(at))
    }

    /// Resolves the host once, checks everything it leads to and connects to the first of those
    /// addresses that answers.
    async fn connect(&self, place: Place, manner: Manner) -> Result<Connection, Trouble> {
        if manner.reach == Reach::Public {
            guard::check_port(place.port).map_err(Trouble::Refused)?;
        }
        let addresses = timeout(
            seconds(FACTS.limits.name_s),
            self.wire.resolve(&place.host, place.port),
        )
        .await
        .map_err(|_| Trouble::Refused(Refusal::SlowName))?
        .map_err(|_| Trouble::Refused(Refusal::Unresolved))?;
        match manner.reach {
            Reach::Public => {
                guard::check(place.port, &addresses, &self.networks).map_err(Trouble::Refused)?;
            }
            Reach::ThisPc if addresses.iter().all(IpAddr::is_loopback) => {}
            Reach::ThisPc => return Err(Trouble::Refused(Refusal::NotThisPc)),
            Reach::Service => {}
        }
        let secure = place.secure.then_some(Secure {
            name: &place.host,
            http2: place.http2,
        });
        // The connection and its encryption each have this long.
        let limit = manner.connect * if place.secure { 2 } else { 1 };
        let mut last = Trouble::Unreachable;
        let mut tried: Vec<IpAddr> = Vec::new();
        for address in addresses {
            if tried.contains(&address) {
                continue;
            }
            tried.push(address);
            let address = SocketAddr::new(address, place.port);
            match timeout(limit, self.wire.open(address, secure)).await {
                // For a page the time is for all of its addresses together.
                Err(_) if manner.reach != Reach::Service => return Err(Trouble::Slow),
                Err(_) => last = Trouble::Slow,
                Ok(Err(error)) if is_tls(&error).is_some() => return Err(no_connection(&error)),
                Ok(Err(error)) => last = no_connection(&error),
                Ok(Ok(opened)) => return handshake(opened, place, manner.silence).await,
            }
        }
        Err(last)
    }

    /// Sends one request. `Err(None)` says that nothing was sent: the connection had closed, or it is
    /// too late, which only the last moment before it can tell.
    async fn send(
        &self,
        mut connection: Connection,
        ask: &Ask<'_>,
    ) -> Result<Answer, Option<Trouble>> {
        let target = ask.target;
        let owes = Owes::new(&connection.owed);
        let sent = match &mut connection.sender {
            Sender::One(sender) => {
                sender.ready().await.map_err(|_| None)?;
                let request = request(ask, target.path.clone(), Some(target.authority()))
                    .ok_or(Some(Trouble::Unreadable))?;
                if ask.is_late() {
                    return Err(None);
                }
                sender
                    .try_send_request(request)
                    .await
                    .map_err(|mut error| (error.take_message().is_some(), error.into_error()))
            }
            Sender::Two(sender) => {
                sender.ready().await.map_err(|_| None)?;
                let request =
                    request(ask, target.whole(), None).ok_or(Some(Trouble::Unreadable))?;
                if ask.is_late() {
                    return Err(None);
                }
                sender
                    .try_send_request(request)
                    .await
                    .map_err(|mut error| (error.take_message().is_some(), error.into_error()))
            }
        };
        let answer = sent.map_err(|(unsent, error)| (!unsent).then(|| while_open(&error)))?;
        let (head, body) = answer.into_parts();
        let owed = owes.keep();
        let kept = if let Sender::Two(sender) = &connection.sender {
            // Others may use it at the same time, so it goes back at once.
            let again = Connection {
                place: connection.place.clone(),
                sender: Sender::Two(sender.clone()),
                owed: connection.owed.clone(),
                since: Instant::now(),
            };
            keep(&self.kept.idle, again);
            None
        } else {
            Some(connection)
        };
        Ok(Answer {
            status: head.status,
            headers: head.headers,
            body,
            connection: kept,
            owed,
            idle: self.kept.idle.clone(),
        })
    }
}

/// Counts an answer a connection owes until it is dropped or kept.
struct Owes(Option<Owed>);

impl Owes {
    fn new(owed: &Owed) -> Self {
        owed.one_more();
        Self(Some(owed.clone()))
    }

    fn keep(mut self) -> Owed {
        self.0.take().unwrap_or_default()
    }
}

impl Drop for Owes {
    fn drop(&mut self) {
        if let Some(owed) = &self.0 {
            owed.one_less();
        }
    }
}

impl Drop for Answer {
    fn drop(&mut self) {
        self.owed.one_less();
    }
}

impl Answer {
    /// The next part of the body as the network brought it, or `None` at its end.
    pub async fn chunk(&mut self) -> Result<Option<Bytes>, Trouble> {
        loop {
            match self.body.frame().await {
                None => {
                    if let Some(mut connection) = self.connection.take() {
                        connection.since = Instant::now();
                        keep(&self.idle, connection);
                    }
                    return Ok(None);
                }
                Some(Err(error)) => return Err(while_open(&error)),
                Some(Ok(frame)) => {
                    if let Ok(data) = frame.into_data() {
                        return Ok(Some(data));
                    }
                }
            }
        }
    }

    pub fn header(&self, name: header::HeaderName) -> String {
        text_of(&self.headers, name)
    }
}

/// A header's text, "" without one. One sent more than once is a list, as the Python client reads it.
pub fn text_of(headers: &HeaderMap, name: impl header::AsHeaderName) -> String {
    let all: Vec<String> = headers.get_all(name).iter().map(words).collect();
    all.join(", ")
}

/// Bytes that are not UTF-8 are read as Latin-1.
pub fn words(value: &HeaderValue) -> String {
    match std::str::from_utf8(value.as_bytes()) {
        Ok(text) => text.to_owned(),
        Err(_) => value.as_bytes().iter().copied().map(char::from).collect(),
    }
}

fn lock<T>(of: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Keeps a connection for the next request, and closes it when none comes in time.
fn keep(idle: &Arc<Mutex<Vec<Connection>>>, connection: Connection) {
    let later = Arc::downgrade(idle);
    let mut idle = lock(idle);
    if idle.len() >= KEPT {
        idle.remove(0);
    }
    idle.push(connection);
    tokio::spawn(async move {
        sleep(KEPT_FOR).await;
        if let Some(idle) = later.upgrade() {
            lock(&idle).retain(Connection::is_fresh);
        }
    });
}

async fn handshake(opened: Opened, place: Place, silence: Duration) -> Result<Connection, Trouble> {
    let owed = Owed::default();
    let stream = TokioIo::new(Watched::new(opened.stream, owed.clone(), silence));
    let sender = if opened.http2 {
        let (sender, connection) = http2::Builder::new(TokioExecutor::new())
            .max_header_list_size(HEADER_BYTES)
            .handshake(stream)
            .await
            .map_err(|_| Trouble::Unreadable)?;
        tokio::spawn(connection);
        Sender::Two(sender)
    } else {
        // As lenient as the Python client with a careless server.
        let (sender, connection) = http1::Builder::new()
            .title_case_headers(true)
            .max_headers(HEADERS)
            .allow_obsolete_multiline_headers_in_responses(true)
            .allow_spaces_after_header_name_in_responses(true)
            .ignore_invalid_headers_in_responses(true)
            .handshake(stream)
            .await
            .map_err(|_| Trouble::Unreadable)?;
        tokio::spawn(connection);
        Sender::One(sender)
    };
    Ok(Connection {
        place,
        sender,
        owed,
        since: Instant::now(),
    })
}

fn request(ask: &Ask<'_>, to: String, host: Option<String>) -> Option<Request<Body>> {
    let headers = ask.headers;
    let mut request = Request::builder()
        .method(ask.method.clone())
        .uri(to)
        .body(Body::new(ask.body.clone()))
        .ok()?;
    let head = request.headers_mut();
    if let Some(host) = host {
        head.insert(header::HOST, host.parse().ok()?);
        head.insert(header::CONNECTION, HeaderValue::from_static("keep-alive"));
    }
    head.insert(header::USER_AGENT, FACTS.user_agent.parse().ok()?);
    // In the order the Python client sends them: cookies come last.
    for (name, value) in headers.iter().filter(|(name, _)| *name != header::COOKIE) {
        head.insert(name, value.clone());
    }
    head.insert(
        header::ACCEPT_ENCODING,
        HeaderValue::from_static("gzip, deflate"),
    );
    if let Some(cookies) = headers.get(header::COOKIE) {
        head.insert(header::COOKIE, cookies.clone());
    }
    Some(request)
}

/// What an error of an open connection means. A silent one is `Watched`'s, inside hyper's.
fn while_open(error: &hyper::Error) -> Trouble {
    let mut cause = error.source();
    while let Some(inner) = cause {
        if let Some(io) = inner.downcast_ref::<io::Error>()
            && io.kind() == io::ErrorKind::TimedOut
        {
            return Trouble::Slow;
        }
        cause = inner.source();
    }
    Trouble::Unreadable
}

fn is_tls(error: &io::Error) -> Option<&rustls::Error> {
    error.get_ref()?.downcast_ref()
}

fn no_connection(error: &io::Error) -> Trouble {
    use rustls::{AlertDescription as Alert, Error};
    match is_tls(error) {
        Some(
            Error::AlertReceived(
                Alert::HandshakeFailure | Alert::ProtocolVersion | Alert::InsufficientSecurity,
            )
            | Error::PeerIncompatible(_),
        ) => Trouble::NoSharedTls,
        _ => Trouble::Unreachable,
    }
}
