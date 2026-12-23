//! How a request is read, what is wrong with it, and its answer.

use std::{io, mem, sync::Arc, time::Duration};

use bytes::Bytes;
use http::StatusCode;
use tokio::{
    net::UnixStream,
    sync::{Semaphore, SemaphorePermit},
};

use crate::{
    api::{
        self, Api, Content, Said, Turned,
        gateway::{self, Opened, chat},
        room::Place,
    },
    files::Files,
    head::LARGEST_HEAD,
    link::{Hello, Link},
    runs::Life,
    socket,
    told::{self, Told},
    words::strip,
};

const STATUS: &str = "/api/status";
/// Far past what the connections allow: it only counts, so that the last requests can be awaited.
const REQUESTS: u32 = 1 << 20;
/// What the log calls an address that is not there.
const ELSEWHERE: &str = "/*";
const LONGEST_METHOD: usize = 16;
/// Past what a renewal takes at most. The Python server waits a little longer (`LAST_S`).
const LAST_LOGIN: Duration = Duration::from_secs(25);
const MOST_HEADERS: usize = 100;
/// What is said of a request that cannot be read.
const INVALID: &str = "Invalid request.";
/// How long a browser may keep the answer to a preflight.
const PREFLIGHT_SECONDS: &str = "7200";

/// A request for something this program serves, from a site address it answers to.
#[derive(Clone, Debug, PartialEq)]
pub struct Wanted {
    /// Its name for the log.
    pub method: &'static str,
    pub path: String,
    pub secure: bool,
    pub from_page: bool,
    /// For what `api` answers.
    pub call: Option<Box<Call>>,
}

/// What else `api` needs of a request.
#[derive(Clone, Debug, PartialEq)]
pub struct Call {
    pub query: String,
    /// The site's own origin, as this client reached it.
    pub origin: String,
    /// The one header of cookies; more than one count for nothing.
    pub cookies: Option<String>,
    pub agent: String,
    /// The token of `Authorization: Bearer`, or "".
    pub bearer: String,
    /// The ID the client says the request has in the logs, or "".
    pub request: String,
    /// Whether the page of another site asks.
    pub is_from_elsewhere: bool,
    /// Whether the browser would show the answer in place of the page.
    pub navigates: bool,
    /// Whether the browser asks for what a frame shows. One that does not say so asks for a page.
    pub is_framed: bool,
    /// How long the head of the request is.
    pub head: usize,
    /// How long its body is, when it sends one.
    pub length: Option<usize>,
    /// Whether that body cannot be taken: too long, no JSON, or not said how long.
    pub is_wrong: bool,
    /// Whether the client waits to hear that its body is wanted.
    pub waits: bool,
    /// What it says a picture or a recording is.
    pub kind: String,
    /// Whether the page asks: the browser says so of what changes something and of a WebSocket.
    pub is_ours: bool,
    /// The answer to a WebSocket's handshake, when it is one.
    pub upgrade: Option<String>,
    /// What a chat socket may do beyond the first version, by its header.
    pub abilities: chat::Abilities,
}

impl Wanted {
    /// A request of which nothing is known.
    fn unread() -> Self {
        Self {
            method: "OTHER",
            path: String::new(),
            secure: false,
            from_page: false,
            call: None,
        }
    }

    /// How long the head and the body are, when a body follows.
    pub fn body(&self) -> Option<(usize, usize)> {
        let call = self.call.as_ref()?;
        call.length.map(|length| (call.head, length))
    }
}

/// What the bytes of a request read so far say.
#[derive(Debug, PartialEq)]
pub enum Look {
    /// Too little to tell.
    More,
    /// It is served.
    Own(Wanted),
    /// All that can be said of it is known already.
    Say(Wanted, Short),
}

/// An answer that needs no look at who asks.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Short {
    Said(StatusCode, &'static str),
    /// A computer asks for the model or its use in another way than they are asked for.
    NoRoute,
    /// The browser asks whether the page, which is hosted apart, may send something here.
    Preflight,
}

/// What `Door::answer` makes of a request.
#[derive(Debug)]
pub enum Answered {
    Reply(Reply),
    /// This program has no answer after all: the Python server gets the same bytes.
    HandOn,
    /// It failed after it changed something, so nobody else may take it up.
    Failed,
}

/// An answer of this program: its headers in order, and its body.
#[derive(Debug)]
pub struct Reply {
    pub status: StatusCode,
    pub headers: Vec<(&'static str, String)>,
    pub body: Content,
}

pub struct Door {
    hello: Hello,
    files: Files,
    link: Arc<Link>,
    api: Arc<Api>,
    requests: Semaphore,
}

impl Door {
    pub fn new(mut hello: Hello, link: Arc<Link>) -> anyhow::Result<Self> {
        let told = hello.accounts.take();
        let accounts = told.ok_or_else(|| anyhow::anyhow!("nothing is told of the accounts"))?;
        let files = Files::new(mem::take(&mut hello.assets));
        let has_sign_in = accounts.discord.is_some() || accounts.google.is_some();
        // Whoever reaches such a site is let in, so nothing but this PC may.
        let is_of_this_pc =
            hello.page.is_empty() && !has_sign_in && hello.hosts.iter().all(is_here);
        anyhow::ensure!(
            !accounts.local || is_of_this_pc,
            "a site without accounts is for this PC alone"
        );
        let (page, most) = (hello.page.clone(), hello.connections);
        let policy = hello.content_security_policy.clone();
        let api = Arc::new(Api::new(accounts, page, policy, most, Arc::clone(&link))?);
        api.serves_requests();
        Ok(Self {
            hello,
            files,
            link,
            api,
            requests: Semaphore::new(REQUESTS as usize),
        })
    }

    /// The most bytes a stream may send for `path`, whichever program answers it: what all may, or
    /// more for a file.
    pub fn largest_body(&self, is_post: bool, path: &str) -> usize {
        // That of a picture is the one it was told: the largest that the Python server takes.
        let own = api::largest_body(is_post, path)
            .filter(|own| *own > api::LARGEST_BODY && !api::is_picture(path));
        self.hello.largest_body.max(own.unwrap_or_default())
    }

    /// The requests of accounts.
    pub fn requests_of_accounts(&self) -> Arc<Life> {
        Arc::clone(self.api.requests_of_accounts())
    }

    /// Counts a request as under way until the permit is dropped.
    pub async fn enter(&self) -> Option<SemaphorePermit<'_>> {
        self.requests.acquire().await.ok()
    }

    /// What counts the requests under way, for a connection that has many.
    pub fn requests(&self) -> &Semaphore {
        &self.requests
    }

    /// Waits until no request is under way, for `longest` at most, and until each login that is being
    /// renewed is saved.
    pub async fn finish(&self, longest: Duration) {
        let _ = tokio::time::timeout(longest, self.requests.acquire_many(REQUESTS)).await;
        let _ = tokio::time::timeout(LAST_LOGIN, self.api.settle()).await;
    }

    /// Gives a request to the Python server: a socket to write it to and read the reply from.
    pub async fn hand_on(&self, told: &mut Told) -> io::Result<UnixStream> {
        let handed = self.link.hand_on(&told.id).await;
        if handed.is_err() {
            told.failed("not-handed-on");
        }
        handed
    }

    /// Decides from the first bytes of an HTTP/1.1 request who answers it.
    ///
    /// Only a request of an address it serves, from a host of the site and, when it may change
    /// something, from the site itself, gets further than here.
    pub fn look(&self, read: &[u8]) -> Look {
        look(&self.hello, &self.files, read)
    }

    /// The answer to a request that goes no further than `look`.
    pub fn short(&self, wanted: &Wanted, short: Short, told: &mut Told) -> Reply {
        if wanted.path.is_empty() {
            told.refused("malformed");
        }
        let mut reply = match short {
            Short::Said(status, words) => self.in_full(wanted, Said::error(status, words)),
            Short::NoRoute => bare(gateway::no_route()),
            Short::Preflight => self.preflight(),
        };
        if !wanted.path.is_empty() {
            told.answered(wanted, reply.status);
        }
        if wanted.method == "HEAD" {
            reply.body = Content::Whole(Bytes::new()); // its length is still told
        }
        reply
    }

    /// Lets the page that is hosted apart send its JSON and recordings, and nothing else.
    fn preflight(&self) -> Reply {
        let headers = [
            ("Access-Control-Allow-Origin", self.hello.page.as_str()),
            ("Access-Control-Allow-Credentials", "true"),
            ("Access-Control-Allow-Methods", "GET, POST"),
            ("Access-Control-Allow-Headers", "Content-Type"),
            ("Access-Control-Max-Age", PREFLIGHT_SECONDS),
            ("Vary", "Origin"),
            ("Content-Length", "0"),
            ("Connection", "close"),
        ];
        Reply {
            status: StatusCode::NO_CONTENT,
            headers: headers.map(|(name, value)| (name, value.to_owned())).into(),
            body: Content::Whole(Bytes::new()),
        }
    }

    /// The answer to a request `look` gave this program, with the whole body it sent. One of `api`
    /// has a line in the log, as the Python server writes one for each request it answers.
    pub async fn answer(&self, wanted: &Wanted, body: Bytes, told: &mut Told) -> Answered {
        if wanted.call.is_some() {
            let (answer, account) = self.api.answer(wanted, body, told.named(wanted).0).await;
            told.account = account;
            return match answer {
                Ok(said) => {
                    if let Some(sign_in) = &said.sign_in {
                        told.sign_in(wanted, sign_in);
                    }
                    match said.body {
                        Content::Whole(_) => told.answered(wanted, said.status),
                        Content::Pieces(_) => told.sending(wanted, said.status),
                    }
                    Answered::Reply(self.reply(wanted, said))
                }
                Err(halt) => told.halted(wanted, halt),
            };
        }
        let found = if wanted.path == STATUS {
            let status = self.api.public_status().await;
            status.map(|status| ("application/json".to_owned(), status))
        } else {
            let file = self.files.read(&wanted.path).await.ok();
            file.map(|(kind, bytes)| (kind.to_owned(), bytes))
        };
        let Some((kind, body)) = found else {
            told.unfinished(wanted, &anyhow::anyhow!("a file of the page is not there"));
            return Answered::Failed;
        };
        let said = Said {
            status: StatusCode::OK,
            kind,
            body: body.into(),
            extra: Vec::new(),
            sign_in: None,
        };
        Answered::Reply(self.reply(wanted, said))
    }

    /// Lets a computer have a WebSocket, or says why not.
    pub async fn open(&self, wanted: &Wanted, told: &mut Told) -> Result<Opened, Answered> {
        let request = told.named(wanted).0.to_owned();
        let (opened, account) = self.api.open(wanted, request).await;
        told.account = account;
        match opened {
            Ok(opened) => {
                told.sending(wanted, StatusCode::SWITCHING_PROTOCOLS);
                Ok(opened)
            }
            Err(Ok(said)) => {
                told.answered(wanted, said.status);
                Err(Answered::Reply(self.reply(wanted, said)))
            }
            Err(Err(halt)) => Err(told.halted(wanted, halt)),
        }
    }

    /// Room for the body of a request, or what happens to the request without reading it.
    pub async fn takes(
        &self,
        wanted: &Wanted,
        length: usize,
        told: &mut Told,
    ) -> Result<Place, Answered> {
        let request = told.named(wanted).0.to_owned();
        match self.api.takes(wanted, length, &request).await {
            Ok(place) => Ok(place),
            Err(Turned::Halt(halt)) => Err(told.halted(wanted, halt)),
            Err(Turned::NoRoom(account)) => {
                Err(Answered::Reply(self.no_room(wanted, account, told)))
            }
            Err(Turned::Said(said, account)) => {
                told.account = account;
                told.answered(wanted, said.status);
                Err(Answered::Reply(self.reply(wanted, *said)))
            }
        }
    }

    /// The answer when there is no room for the body of a request, or for the rest of it.
    pub fn no_room(&self, wanted: &Wanted, account: String, told: &mut Told) -> Reply {
        let request = told.named(wanted).0;
        told::refused(request, Some(&account), "large-body", "no-room");
        told.account = account;
        let said = gateway::no_room(&wanted.path);
        told.answered(wanted, said.status);
        self.reply(wanted, said)
    }

    /// The answer to a client that sends less of a body than it said, or is too slow with it.
    pub fn not_whole(&self, wanted: &Wanted, is_slow: bool, told: &Told) -> Reply {
        let said = api::not_whole(&wanted.path, is_slow);
        told.answered(wanted, said.status);
        self.reply(wanted, said)
    }

    fn reply(&self, wanted: &Wanted, said: Said) -> Reply {
        if gateway::is_bare(&wanted.path) {
            return bare(said);
        }
        self.in_full(wanted, said)
    }

    /// An answer with all the headers that a page needs.
    fn in_full(&self, wanted: &Wanted, said: Said) -> Reply {
        let hello = &self.hello;
        let length = match &said.body {
            Content::Whole(body) => Some(body.len() as u64),
            Content::Pieces(pieces) => pieces.size,
        };
        let caching = match length {
            Some(_) => "no-store",
            None => "no-store, no-transform",
        };
        let mut headers = vec![
            ("Content-Type", said.kind),
            ("Cache-Control", caching.to_owned()),
        ];
        if length.is_none() {
            headers.push(("Transfer-Encoding", "chunked".to_owned()));
            headers.push(("X-Accel-Buffering", "no".to_owned()));
        }
        headers.push(("X-Content-Type-Options", "nosniff".to_owned()));
        if !said.extra.iter().any(|(name, _)| *name == api::POLICY) {
            headers.push((api::POLICY, hello.content_security_policy.clone()));
        }
        headers.extend([
            ("Referrer-Policy", "no-referrer".to_owned()),
            ("Permissions-Policy", hello.permissions_policy.clone()),
            ("Connection", "close".to_owned()),
        ]);
        if wanted.secure {
            headers.push(("Strict-Transport-Security", "max-age=86400".to_owned()));
        }
        if wanted.from_page {
            headers.push(("Access-Control-Allow-Origin", hello.page.clone()));
            headers.push(("Access-Control-Allow-Credentials", "true".to_owned()));
            headers.push(("Vary", "Origin".to_owned()));
        }
        headers.extend(said.extra);
        if let Some(length) = length {
            headers.push(("Content-Length", length.to_string()));
        }
        if let Some(tls) = &hello.tls {
            headers.push(("Alt-Svc", tls.alt_svc.clone()));
        }
        Reply {
            status: said.status,
            headers,
            body: said.body,
        }
    }
}

/// An answer to a computer, which needs none of the headers for a browser.
fn bare(said: Said) -> Reply {
    let mut headers = vec![
        ("Content-Type", said.kind),
        ("Cache-Control", "no-store".to_owned()),
        ("X-Content-Type-Options", "nosniff".to_owned()),
        ("Connection", "close".to_owned()),
    ];
    headers.push(match &said.body {
        Content::Whole(body) => ("Content-Length", body.len().to_string()),
        Content::Pieces(_) => ("Transfer-Encoding", "chunked".to_owned()),
    });
    headers.extend(said.extra);
    Reply {
        status: said.status,
        headers,
        body: said.body,
    }
}

/// The first line of a request: its method, what it asks for, and whether it speaks HTTP/1.1.
fn first_line(line: &[u8]) -> Result<(&str, &str, bool), StatusCode> {
    let line = std::str::from_utf8(line).map_err(|_| StatusCode::BAD_REQUEST)?;
    let words: Vec<_> = line.split(' ').collect();
    let [method, target, version] = words[..] else {
        return Err(StatusCode::BAD_REQUEST);
    };
    let is_method = (1..=LONGEST_METHOD).contains(&method.len())
        && method.bytes().all(|byte| byte.is_ascii_uppercase());
    let is_target = target.starts_with('/') && target.bytes().all(|byte| byte.is_ascii_graphic());
    let is_new = match version {
        "HTTP/1.1" => true,
        "HTTP/1.0" => false,
        _ if version.starts_with("HTTP/") => return Err(StatusCode::HTTP_VERSION_NOT_SUPPORTED),
        _ => return Err(StatusCode::BAD_REQUEST),
    };
    if is_method && is_target {
        Ok((method, target, is_new))
    } else {
        Err(StatusCode::BAD_REQUEST)
    }
}

/// A method by its name in the log.
fn method_of(method: &str) -> &'static str {
    const KNOWN: [&str; 7] = ["GET", "POST", "OPTIONS", "HEAD", "PUT", "PATCH", "DELETE"];
    let known = KNOWN.into_iter().find(|known| *known == method);
    known.unwrap_or("OTHER")
}

/// Whether only this PC gets to a host: a name that others can have, too, is none.
fn is_here((host, origin): &(String, String)) -> bool {
    let name = host.rsplit_once(':').map_or(&**host, |(name, _)| name);
    let is_of_it = ["http", "https"]
        .iter()
        .any(|scheme| *origin == format!("{scheme}://{host}"));
    is_of_it && matches!(name, "127.0.0.1" | "localhost" | "[::1]")
}

fn look(hello: &Hello, files: &Files, read: &[u8]) -> Look {
    let bad = |status| Look::Say(Wanted::unread(), Short::Said(status, INVALID));
    if read
        .first()
        .is_some_and(|first| !first.is_ascii_uppercase())
    {
        return bad(StatusCode::BAD_REQUEST);
    }
    let Some(end) = read.iter().position(|byte| *byte == b'\n') else {
        return if read.len() > LARGEST_HEAD {
            bad(StatusCode::URI_TOO_LONG)
        } else {
            Look::More
        };
    };
    let Some(line) = read[..end].strip_suffix(b"\r") else {
        return bad(StatusCode::BAD_REQUEST);
    };
    let (method, target, is_new) = match first_line(line) {
        Ok(line) => line,
        Err(status) => return bad(status),
    };
    let head = read.windows(4).position(|bytes| bytes == b"\r\n\r\n");
    let head = head.map(|at| at + 4);
    // The parser lets a line end in a bare line feed, which a proxy before this may read otherwise.
    let is_odd = |bytes: &[u8]| matches!(bytes, [before, b'\n'] if *before != b'\r');
    if read[..head.unwrap_or(read.len())].windows(2).any(is_odd) {
        return bad(StatusCode::BAD_REQUEST);
    }
    let is_long = head.unwrap_or(read.len()) > LARGEST_HEAD;
    let head = match head {
        _ if is_long => return bad(StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE),
        Some(head) => head,
        None => return Look::More,
    };
    let mut headers = [httparse::EMPTY_HEADER; MOST_HEADERS];
    let mut request = httparse::Request::new(&mut headers);
    match request.parse(&read[..head]) {
        Ok(httparse::Status::Complete(_)) => {}
        Err(httparse::Error::TooManyHeaders) => {
            return bad(StatusCode::REQUEST_HEADER_FIELDS_TOO_LARGE);
        }
        _ => return bad(StatusCode::BAD_REQUEST),
    }
    let all = |wanted: &str| -> Vec<&[u8]> {
        request
            .headers
            .iter()
            .filter(|header| header.name.eq_ignore_ascii_case(wanted))
            .map(|header| header.value)
            .collect()
    };
    let is_post = method == "POST";
    let before = target.split('#').next().unwrap_or_default();
    let (path, query) = before.split_once('?').unwrap_or((before, ""));
    let largest = api::largest_body(is_post, path);
    let is_file = !is_post && (path == STATUS || files.has(path));
    let is_bare = gateway::is_bare(path);
    let mut wanted = Wanted {
        method: method_of(method),
        path: match largest.is_some() || is_file || is_bare {
            true => path.to_owned(),
            false => ELSEWHERE.to_owned(), // the log says no more of it
        },
        secure: false,
        from_page: false,
        call: None,
    };
    if !matches!(method, "GET" | "POST" | "OPTIONS") {
        return Look::Say(wanted, Short::Said(StatusCode::NOT_IMPLEMENTED, INVALID));
    }
    let foreign = const { jarvis_contracts::TEXTS.at("voice").at("elsewhere").words() };
    let mut hosts = hello.hosts.iter();
    let known = match all("host")[..] {
        [host] => hosts.find(|(known, _)| known.as_bytes() == host),
        _ => None,
    };
    let Some((_, origin)) = known else {
        let status = match method {
            "GET" => StatusCode::MISDIRECTED_REQUEST,
            _ => StatusCode::FORBIDDEN,
        };
        return Look::Say(wanted, Short::Said(status, foreign));
    };
    let from_page = !hello.page.is_empty() && all("origin") == [hello.page.as_bytes()];
    wanted.secure = origin.starts_with("https://");
    wanted.from_page = from_page;
    if method == "OPTIONS" {
        let asks = all("access-control-request-method");
        let may = from_page && matches!(asks.first(), Some(&(b"GET" | b"POST")));
        return Look::Say(
            wanted,
            match may {
                true => Short::Preflight,
                false => Short::Said(StatusCode::FORBIDDEN, foreign),
            },
        );
    }
    let is_ours = from_page || all("origin") == [origin.as_bytes()];
    // One with a query is not the address that a computer sends to.
    let is_for_computers = path == target && api::is_for_computers(path);
    if is_post && !is_ours && !(is_for_computers && (largest.is_some() || is_bare)) {
        return Look::Say(wanted, Short::Said(StatusCode::FORBIDDEN, foreign));
    }
    let takes_query = match is_post {
        true => api::is_form(path),
        false => !is_bare,
    };
    if (largest.is_none() && !is_file) || (!takes_query && path != target) {
        return Look::Say(
            wanted,
            match is_bare && !(is_post && path != target) {
                true => Short::NoRoute,
                false => Short::Said(StatusCode::NOT_FOUND, api::NOWHERE),
            },
        );
    }
    let (mut length, mut is_wrong) = (None, false);
    if let Some(largest) = largest.filter(|_| is_post) {
        let said = one_length(&all);
        let whole = body_length(&all, largest);
        length = Some(if api::is_file(path) {
            said.unwrap_or_default() // `api` says what is wrong with it
        } else if api::needs_no_body(path) {
            said.filter(|said| *said <= largest).unwrap_or_default()
        } else {
            is_wrong = whole.is_none();
            whole.or(said).unwrap_or_default()
        });
    }
    let first = |name: &str| all(name).first().map(|value| latin1(value));
    let mut upgrade = None;
    if gateway::is_socket(path) || api::is_socket(path) {
        // What is no plain handshake is told so by `api`. A page has an origin, and only the client of
        // this repository asks a computer's address, without one.
        let mut odd = vec!["content-length", "transfer-encoding"];
        if gateway::is_socket(path) {
            odd.push("origin");
        }
        upgrade = socket::accept(|name| first(name).filter(|_| all(name).len() == 1))
            .filter(|_| is_new && (path != gateway::CHAT || path == target))
            .filter(|_| odd.iter().all(|name| all(name).is_empty()));
    }
    let expects = first("expect").is_some_and(|said| said.eq_ignore_ascii_case("100-continue"));
    wanted.call = largest.map(|_| {
        Box::new(Call {
            query: query.to_owned(),
            origin: origin.clone(),
            cookies: first("cookie").filter(|_| all("cookie").len() == 1),
            agent: first("user-agent").unwrap_or_default(),
            bearer: first("authorization")
                .filter(|_| all("authorization").len() == 1)
                .and_then(|said| Some(strip(said.strip_prefix("Bearer ")?).to_owned()))
                .unwrap_or_default(),
            request: first(jarvis_contracts::LOGS.at("header").words()).unwrap_or_default(),
            is_from_elsewhere: first("sec-fetch-site").as_deref() == Some("cross-site"),
            navigates: first("sec-fetch-mode").as_deref() == Some("navigate"),
            is_framed: first("sec-fetch-dest").as_deref() == Some("iframe"),
            head,
            length,
            is_wrong,
            waits: expects && is_new,
            kind: if api::is_file(path) {
                kind(&all)
            } else {
                String::new()
            },
            is_ours,
            upgrade,
            abilities: chat::Abilities::read(&first(chat::HEADER).unwrap_or_default()),
        })
    });
    Look::Own(wanted)
}

/// The length of a JSON body no longer than `largest`, said once and plainly.
fn body_length<'a>(all: &impl Fn(&str) -> Vec<&'a [u8]>, largest: usize) -> Option<usize> {
    let [kind] = &all("content-type")[..] else {
        return None;
    };
    let kind = kind.split(|byte| *byte == b';').next()?;
    let is_json = kind.trim_ascii().eq_ignore_ascii_case(b"application/json");
    if !is_json {
        return None;
    }
    one_length(all).filter(|length| (1..=largest).contains(length))
}

/// The length of a body, said once and plainly.
fn one_length<'a>(all: &impl Fn(&str) -> Vec<&'a [u8]>) -> Option<usize> {
    let [length] = all("content-length")[..] else {
        return None;
    };
    let is_plain = !length.is_empty() && length.iter().all(u8::is_ascii_digit);
    if !is_plain || !all("transfer-encoding").is_empty() {
        return None;
    }
    std::str::from_utf8(length).ok()?.parse().ok()
}

/// What a body says it is, or "".
fn kind<'a>(all: &impl Fn(&str) -> Vec<&'a [u8]>) -> String {
    let kinds = all("content-type");
    let kind = kinds.first().copied().unwrap_or_default();
    let kind = kind.split(|byte| *byte == b';').next().unwrap_or_default();
    latin1(kind.trim_ascii()).to_ascii_lowercase()
}

/// Bytes as the Python server reads them in a header.
fn latin1(bytes: &[u8]) -> String {
    bytes.iter().copied().map(char::from).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn site() -> (Hello, Files) {
        let mut hello: Hello = serde_json::from_value(serde_json::json!({
            "hosts": [
                ["chat.test", "https://chat.test"],
                ["127.0.0.1:8765", "http://127.0.0.1:8765"],
            ],
            "page": "https://page.test",
            "content_security_policy": "", "permissions_policy": "",
            "assets": {"/": ["/ui/index.html", "text/html"]},
            "connections": 1, "largest_body": 1, "tls": null, "log_level": "INFO",
            "accounts": null,
        }))
        .unwrap();
        let files = Files::new(mem::take(&mut hello.assets));
        (hello, files)
    }

    fn own(secure: bool, from_page: bool) -> Look {
        Look::Own(Wanted {
            method: "GET",
            path: "/".to_owned(),
            secure,
            from_page,
            call: None,
        })
    }

    #[test]
    fn only_a_whole_plain_get_of_its_own_addresses_is_answered_here() {
        let (hello, files) = site();
        let look = |request: &str| look(&hello, &files, request.as_bytes());
        assert_eq!(
            look("GET /?link=failed HTTP/1.1\r\nHost: chat.test\r\n\r\n"),
            own(true, false)
        );
        assert_eq!(
            look("GET / HTTP/1.1\r\nhost: 127.0.0.1:8765\r\nOrigin: https://page.test\r\n\r\n"),
            own(false, true)
        );
        for same in [
            "GET / HTTP/1.0\r\nHost: chat.test\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test \r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test\r\nExpect: 100-continue\r\n\r\n",
        ] {
            assert_eq!(look(same), own(true, false), "{same:?}");
        }
        for (request, status) in [
            ("GET / HTTP/1.1\r\nHost: chat.test \n\r\n\r\n", 400),
            ("GET / HTTP/1.1\r\nHost: chat.test\nX-A: 1\r\n\r\n", 400),
            (
                "GET / HTTP/1.1\r\nHost: chat.test\r\n folded: 1\r\n\r\n",
                400,
            ),
            ("GET / HTTP/1.1\r\nHost : chat.test\r\n\r\n", 400),
            ("GET /\r\n", 400),
            ("GET / HTTP/1.1\n", 400),
            ("GET  / HTTP/1.1\r\n", 400),
            ("GET /\u{e9} HTTP/1.1\r\n", 400),
            ("GET https://chat.test/ HTTP/1.1\r\n", 400),
            ("get / HTTP/1.1\r\n", 400),
            ("\r\nGET / HTTP/1.1\r\n", 400),
            ("\x16\x03\x01", 400),
            ("GET / HTTP/2.0\r\n", 505),
            ("HEAD / HTTP/1.1\r\nHost: chat.test\r\n\r\n", 501),
            ("PUT / HTTP/1.1\r\nHost: other.test\r\n\r\n", 501),
            ("GET / HTTP/1.1\r\n\r\n", 421),
            ("GET / HTTP/1.1\r\nHost: other.test\r\n\r\n", 421),
            (
                "GET / HTTP/1.1\r\nHost: chat.test\r\nHost: chat.test\r\n\r\n",
                421,
            ),
            ("GET //chat.css HTTP/1.1\r\nHost: chat.test\r\n\r\n", 404),
            ("GET /api/none HTTP/1.1\r\nHost: chat.test\r\n\r\n", 404),
            ("GET /api/send HTTP/1.1\r\nHost: chat.test\r\n\r\n", 404),
        ] {
            assert_eq!(status_of(look(request)), status, "{request:?}");
        }
    }

    /// The status of an answer that needs no look at who asks.
    fn status_of(look: Look) -> u16 {
        match look {
            Look::Say(_, Short::Said(status, _)) => status.as_u16(),
            Look::Say(_, Short::Preflight) => 204,
            other => panic!("{other:?}"),
        }
    }

    #[test]
    fn only_the_page_that_is_hosted_apart_may_ask_what_it_may_send() {
        let (hello, files) = site();
        let look = |host: &str, headers: &str| {
            let head = format!("OPTIONS /api/any HTTP/1.1\r\nHost: {host}\r\n{headers}\r\n");
            status_of(look(&hello, &files, head.as_bytes()))
        };
        let page = "Origin: https://page.test\r\n";
        let post = "Access-Control-Request-Method: POST\r\n";
        assert_eq!(look("chat.test", &format!("{page}{post}")), 204);
        assert_eq!(
            look(
                "chat.test",
                &format!("{page}{}", post.replace("POST", "GET"))
            ),
            204
        );
        for (host, headers) in [
            ("other.test", format!("{page}{post}")),
            ("chat.test", post.to_owned()),
            ("chat.test", page.to_owned()),
            ("chat.test", format!("{page}{page}{post}")),
            ("chat.test", format!("Origin: https://chat.test\r\n{post}")),
            ("chat.test", format!("Origin: null\r\n{post}")),
            (
                "chat.test",
                format!("{page}{}", post.replace("POST", "PUT")),
            ),
        ] {
            assert_eq!(look(host, &headers), 403, "{host} {headers:?}");
        }
        let mut alone = hello;
        alone.page = String::new();
        let head = format!("OPTIONS / HTTP/1.1\r\nHost: chat.test\r\nOrigin: \r\n{post}\r\n");
        assert_eq!(status_of(super::look(&alone, &files, head.as_bytes())), 403);
    }

    #[test]
    fn a_change_is_taken_only_from_the_site_and_with_a_plain_body() {
        let (hello, files) = site();
        let look = |request: &str| look(&hello, &files, request.as_bytes());
        let post = |path: &str, headers: &str| {
            format!("POST {path} HTTP/1.1\r\nHost: chat.test\r\n{headers}\r\n{{}}")
        };
        let ours = "Origin: https://chat.test\r\n";
        let page = "Origin: https://page.test\r\n";
        let body = "Content-Type: application/json\r\nContent-Length: 2\r\n";
        for origin in [ours, page] {
            let request = post("/api/consent", &format!("{origin}{body}"));
            let Look::Own(wanted) = look(&request) else {
                panic!("{request:?}");
            };
            assert_eq!(wanted.body(), Some((request.len() - 2, 2)));
        }
        assert!(matches!(look(&post("/device/start", body)), Look::Own(_)));
        let elsewhere = "Origin: http://127.0.0.1:8765\r\n";
        for (path, headers, status) in [
            ("/api/consent", body.to_owned(), 403),
            ("/api/consent", format!("Origin: null\r\n{body}"), 403),
            ("/api/consent", format!("{elsewhere}{body}"), 403),
            ("/api/consent", format!("{ours}{ours}{body}"), 403),
            ("/api/none", body.to_owned(), 403),
            ("/api/none", format!("{ours}{body}"), 404),
            ("/api/consent?x", format!("{ours}{body}"), 404),
            ("/api/me", format!("{ours}{body}"), 404),
            ("/device/start?x", body.to_owned(), 403),
            ("/device/start?x", format!("{ours}{body}"), 404),
            ("/gateway/v1/none", body.to_owned(), 403),
        ] {
            let said = status_of(look(&post(path, &headers)));
            assert_eq!(said, status, "{path} {headers:?}");
        }
        let long = body.replace(": 2", ": 64001");
        for (path, headers, length) in [
            (
                "/api/consent",
                format!("{ours}{body}Content-Length: 2\r\n"),
                0,
            ),
            (
                "/api/consent",
                format!("{ours}{body}Transfer-Encoding: chunked\r\n"),
                0,
            ),
            ("/api/consent", format!("{ours}Content-Length: 2\r\n"), 2),
            (
                "/api/consent",
                format!("{ours}{}", body.replace("json", "jsonp")),
                2,
            ),
            (
                "/api/consent",
                format!("{ours}{}", body.replace(": 2", ": +2")),
                0,
            ),
            (
                "/api/consent",
                format!("{ours}{}", body.replace(": 2", ": 0")),
                0,
            ),
            ("/api/consent", format!("{ours}{long}"), 64001),
            ("/device/start", body.replace(": 2", ": 4097"), 4097),
            ("/gateway/v1/speech", String::new(), 0),
        ] {
            let Look::Own(wanted) = look(&post(path, &headers)) else {
                panic!("{path} {headers:?}");
            };
            let call = wanted.call.unwrap();
            assert!(call.is_wrong, "{path} {headers:?}");
            assert_eq!(call.length, Some(length), "{path} {headers:?}");
        }
        for path in ["/artifact-auth/logout?a=b", "/gateway/v1/spotify/connect"] {
            let Look::Own(wanted) = look(&post(path, ours)) else {
                panic!("{path}");
            };
            let call = wanted.call.unwrap();
            assert!(!call.is_wrong && call.length == Some(0), "{path}");
        }
    }

    #[test]
    fn a_site_without_sign_in_has_only_hosts_of_this_pc() {
        let is = |host: &str, origin: &str| is_here(&(host.to_owned(), origin.to_owned()));
        for host in ["127.0.0.1:8765", "localhost:8765", "[::1]:8765"] {
            assert!(is(host, &format!("http://{host}")));
            assert!(is(host, &format!("https://{host}")));
            assert!(!is(host, "https://chat.test"));
        }
        for host in [
            "chat.test",
            "localhost.chat.test:80",
            "127.0.0.1.chat.test:80",
            "127.0.0.2:80",
            "0.0.0.0:80",
            "",
        ] {
            assert!(!is(host, &format!("http://{host}")), "{host}");
        }
    }

    #[test]
    fn only_a_clean_handshake_of_a_computer_opens_a_socket() {
        let (hello, files) = site();
        let look = |target: &str, headers: &str| {
            let head = format!("GET {target} HTTP/1.1\r\nHost: chat.test\r\n{headers}\r\n");
            look(&hello, &files, head.as_bytes())
        };
        // It is answered, and gets no socket.
        let is_plain = |target: &str, headers: &str| match look(target, headers) {
            Look::Own(wanted) => wanted.call.unwrap().upgrade.is_none(),
            other => panic!("{other:?}"),
        };
        let good = "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n\
                    Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n";
        let Look::Own(wanted) = look(gateway::CHAT, good) else {
            panic!("it is one");
        };
        let accept = wanted.call.unwrap().upgrade;
        assert_eq!(accept.as_deref(), Some("s3pPLMBiTxaQ9kYGzzhZRbK+xOo="));
        for more in [
            "Origin: https://chat.test\r\n",
            "Content-Length: 0\r\n",
            "Transfer-Encoding: chunked\r\n",
            "Upgrade: websocket\r\n",
        ] {
            assert!(is_plain(gateway::CHAT, &format!("{good}{more}")), "{more}");
        }
        assert!(is_plain(gateway::CHAT, ""));
        for path in ["listen", "wake-listen"] {
            let path = format!("/gateway/v1/{path}?request=1");
            let Look::Own(wanted) = look(&path, good) else {
                panic!("it is one, too");
            };
            let call = wanted.call.unwrap();
            assert_eq!(
                (call.query.as_str(), call.upgrade),
                ("request=1", accept.clone())
            );
            assert!(is_plain(&path, ""));
            assert!(is_plain(
                &path,
                &format!("{good}Origin: https://chat.test\r\n")
            ));
        }
        assert!(is_plain("/gateway/v1/chat/ws?a", good), "it takes no query");
        let Look::Own(wanted) = look("/", good) else {
            panic!("a page has no socket");
        };
        assert!(wanted.call.is_none());
    }

    #[test]
    fn a_request_is_read_no_further_than_it_takes_to_decide() {
        let (hello, files) = site();
        let whole = b"GET / HTTP/1.1\r\nHost: chat.test\r\n\r\n";
        for end in 0..whole.len() {
            assert_eq!(look(&hello, &files, &whole[..end]), Look::More, "{end}");
        }
        let long = [b"GET /".as_slice(), &[b'a'; LARGEST_HEAD]].concat();
        assert_eq!(status_of(look(&hello, &files, &long)), 414);
        let many = [&whole[..16], &b"X-A: b\r\n".repeat(LARGEST_HEAD / 8)].concat();
        assert_eq!(status_of(look(&hello, &files, &many)), 431);
        let few = [
            &whole[..16],
            &b"X-A: b\r\n".repeat(MOST_HEADERS + 1),
            b"\r\n",
        ]
        .concat();
        assert_eq!(status_of(look(&hello, &files, &few)), 431);
    }

    #[test]
    fn an_origin_said_twice_is_not_the_pages() {
        let (hello, files) = site();
        let twice = "Origin: https://page.test\r\n".repeat(2);
        let request = format!("GET / HTTP/1.1\r\nHost: chat.test\r\n{twice}\r\n");
        assert_eq!(look(&hello, &files, request.as_bytes()), own(true, false));
    }
}
