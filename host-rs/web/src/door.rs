//! Which requests this program answers itself, and those answers.

use std::{io, mem, sync::Arc, time::Duration};

use bytes::Bytes;
use http::StatusCode;
use tokio::{
    net::UnixStream,
    sync::{Semaphore, SemaphorePermit},
};

use crate::{
    api::{
        self, Api, Content, Halt, Said, Turned,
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
/// A longer first line, or more headers, is for the Python server to refuse.
const LONGEST_LINE: usize = 8 * 1024;
/// Past what a renewal takes at most. The Python server waits a little longer (`LAST_S`).
const LAST_LOGIN: Duration = Duration::from_secs(25);
const MOST_HEADERS: usize = 64;

/// A request for something this program serves, from a site address it answers to.
#[derive(Clone, Debug, PartialEq)]
pub struct Wanted {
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
    /// This program answers it.
    Own(Wanted),
    /// The Python server answers it, whatever is wrong with it included.
    HandOn,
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
    api: Option<Arc<Api>>,
    requests: Semaphore,
}

impl Door {
    pub fn new(mut hello: Hello, link: Arc<Link>) -> anyhow::Result<Self> {
        let files = Files::new(mem::take(&mut hello.assets));
        let accounts = hello.accounts.take();
        let api = accounts
            .map(|accounts| {
                let (page, most) = (hello.page.clone(), hello.connections);
                let policy = hello.content_security_policy.clone();
                Api::new(accounts, page, policy, most, Arc::clone(&link)).map(Arc::new)
            })
            .transpose()?;
        if let Some(api) = &api {
            api.serves_requests();
        }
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

    /// The requests of accounts, when this program answers for accounts.
    pub fn requests_of_accounts(&self) -> Option<Arc<Life>> {
        let api = self.api.as_ref()?;
        Some(Arc::clone(api.requests_of_accounts()))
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
        if let Some(api) = &self.api {
            let _ = tokio::time::timeout(LAST_LOGIN, api.settle()).await;
        }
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
    /// Only a request that both servers would read the same way is this program's: of an address
    /// it serves, whole, from a host of the site and, when it may change something, from the site
    /// itself. Anything else is handed on as it came, so its answer cannot differ.
    pub fn look(&self, read: &[u8]) -> Look {
        look(&self.hello, &self.files, self.api.is_some(), read)
    }

    /// The answer to a request `look` gave this program, with the whole body it sent. One of `api`
    /// has a line in the log, as the Python server writes one for each request it answers.
    pub async fn answer(&self, wanted: &Wanted, body: Bytes, told: &mut Told) -> Answered {
        if let (Some(api), Some(_)) = (&self.api, &wanted.call) {
            let (answer, account) = api.answer(wanted, body, told.named(wanted).0).await;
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
                Err(Halt::HandOn) => Answered::HandOn,
                Err(Halt::Broken(error)) => {
                    told.unfinished(wanted, &error);
                    Answered::Failed
                }
            };
        }
        let found = if wanted.path == STATUS {
            let status = match &self.api {
                Some(api) => api.public_status().await,
                None => self.link.status().await,
            };
            status.map(|status| ("application/json".to_owned(), status))
        } else {
            let file = self.files.read(&wanted.path).await.ok();
            file.map(|(kind, bytes)| (kind.to_owned(), bytes))
        };
        let Some((kind, body)) = found else {
            return Answered::HandOn;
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
        let (Some(api), Some(_)) = (&self.api, &wanted.call) else {
            return Err(Answered::HandOn);
        };
        let request = told.named(wanted).0.to_owned();
        let (opened, account) = api.open(wanted, request).await;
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
            Err(Err(_)) => Err(Answered::HandOn),
        }
    }

    /// Room for the body of a request, or what happens to the request without reading it.
    pub async fn takes(
        &self,
        wanted: &Wanted,
        length: usize,
        told: &mut Told,
    ) -> Result<Place, Answered> {
        let Some(api) = &self.api else {
            return Ok(Place::default());
        };
        match api.takes(wanted, length).await {
            Ok(place) => Ok(place),
            Err(Turned::HandOn) => Err(Answered::HandOn),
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

    /// The answer to a client that is too slow with its body.
    pub fn too_slow(&self, wanted: &Wanted, told: &Told) -> Reply {
        let said = api::unreadable(&wanted.path);
        told.answered(wanted, said.status);
        self.reply(wanted, said)
    }

    fn reply(&self, wanted: &Wanted, said: Said) -> Reply {
        if gateway::is_bare(&wanted.path) {
            return bare(said);
        }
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

fn look(hello: &Hello, files: &Files, has_api: bool, read: &[u8]) -> Look {
    const STARTS: [&[u8]; 2] = [b"GET /", b"POST /"];
    if !STARTS
        .iter()
        .any(|start| read.starts_with(&start[..read.len().min(start.len())]))
    {
        return Look::HandOn;
    }
    let Some(end) = read.iter().position(|byte| *byte == b'\n') else {
        return if read.len() > LONGEST_LINE {
            Look::HandOn
        } else {
            Look::More
        };
    };
    let line = read[..end]
        .strip_suffix(b" HTTP/1.1\r")
        .filter(|line| line.iter().all(|byte| (b' '..=b'~').contains(byte)))
        .and_then(|line| std::str::from_utf8(line).ok())
        .and_then(|line| line.split_once(' '))
        .filter(|(_, target)| !target.contains(' '));
    let Some((method, target)) = line else {
        return Look::HandOn;
    };
    let is_post = method == "POST";
    let before = target.split('#').next().unwrap_or_default();
    let (path, query) = before.split_once('?').unwrap_or((before, ""));
    let largest = api::largest_body(is_post, path).filter(|_| has_api);
    let is_file = !is_post && (path == STATUS || files.has(path));
    // Whoever changes something is told what a query means by the Python server.
    let is_form = is_post && api::is_form(path);
    let is_bare = (is_post && !is_form) || gateway::is_bare(path) || path == gateway::CHAT;
    if (largest.is_none() && !is_file) || (is_bare && path != target) {
        return Look::HandOn;
    }
    let head = read.windows(4).position(|bytes| bytes == b"\r\n\r\n");
    let head = head.map(|at| at + 4);
    // The parser drops a space at the end of a line, which the Python server takes for part of the
    // value, and it lets a line end in a bare line feed.
    let is_odd = |bytes: &[u8]| match bytes {
        [b' ' | b'\t', b'\r'] => true,
        [before, b'\n'] => *before != b'\r',
        _ => false,
    };
    if read[..head.unwrap_or(read.len())].windows(2).any(is_odd) {
        return Look::HandOn;
    }
    let Some(head) = head else {
        return if read.len() > LARGEST_HEAD {
            Look::HandOn
        } else {
            Look::More
        };
    };
    let mut headers = [httparse::EMPTY_HEADER; MOST_HEADERS];
    let mut request = httparse::Request::new(&mut headers);
    if !matches!(
        request.parse(&read[..head]),
        Ok(httparse::Status::Complete(_))
    ) {
        return Look::HandOn;
    }
    let all = |wanted: &str| -> Vec<&[u8]> {
        request
            .headers
            .iter()
            .filter(|header| header.name.eq_ignore_ascii_case(wanted))
            .map(|header| header.value)
            .collect()
    };
    let [host] = all("host")[..] else {
        return Look::HandOn;
    };
    let mut hosts = hello.hosts.iter();
    let Some((_, origin)) = hosts.find(|(known, _)| known.as_bytes() == host) else {
        return Look::HandOn;
    };
    let from_page = !hello.page.is_empty() && all("origin") == [hello.page.as_bytes()];
    if !all("expect").is_empty() {
        return Look::HandOn;
    }
    let is_ours = from_page || all("origin") == [origin.as_bytes()];
    let mut length = None;
    if is_post {
        length = if is_form {
            let is_empty = all("content-length") == [b"0"] && all("transfer-encoding").is_empty();
            is_empty.then_some(0)
        } else if api::is_file(path) {
            one_length(&all) // `api` says what is wrong with it
        } else {
            largest.and_then(|largest| body_length(&all, largest))
        };
        if length.is_none() || (!is_ours && !api::is_for_computers(path)) {
            return Look::HandOn;
        }
    }
    let first = |name: &str| all(name).first().map(|value| latin1(value));
    let mut upgrade = None;
    if gateway::is_socket(path) {
        upgrade = socket::accept(|name| first(name).filter(|_| all(name).len() == 1));
        // A page has an origin, and only the client of this repository asks without one. The Python
        // server tells the others so.
        let is_odd = |name: &&str| !all(name).is_empty();
        if upgrade.is_none()
            || ["origin", "content-length", "transfer-encoding"]
                .iter()
                .any(is_odd)
        {
            return Look::HandOn;
        }
    } else if api::is_socket(path) {
        // What is no plain handshake is told so by `api`.
        let has_body = ["content-length", "transfer-encoding"].map(|name| !all(name).is_empty());
        upgrade = socket::accept(|name| first(name).filter(|_| all(name).len() == 1))
            .filter(|_| !has_body.contains(&true));
    }
    let call = largest.map(|_| {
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
    Look::Own(Wanted {
        path: path.to_owned(),
        secure: origin.starts_with("https://"),
        from_page,
        call,
    })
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
            path: "/".to_owned(),
            secure,
            from_page,
            call: None,
        })
    }

    #[test]
    fn only_a_whole_plain_get_of_its_own_addresses_is_answered_here() {
        let (hello, files) = site();
        let look = |request: &str| look(&hello, &files, true, request.as_bytes());
        assert_eq!(
            look("GET /?link=failed HTTP/1.1\r\nHost: chat.test\r\n\r\n"),
            own(true, false)
        );
        assert_eq!(
            look("GET / HTTP/1.1\r\nhost: 127.0.0.1:8765\r\nOrigin: https://page.test\r\n\r\n"),
            own(false, true)
        );
        for request in [
            "HEAD / HTTP/1.1\r\nHost: chat.test\r\n\r\n",
            "GET /api/none HTTP/1.1\r\n",
            "GET / HTTP/1.0\r\nHost: chat.test\r\n\r\n",
            "GET /\r\n",
            "GET //chat.css HTTP/1.1\r\n",
            "GET https://chat.test/ HTTP/1.1\r\n",
            "GET / HTTP/1.1\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: other.test\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test\r\nHost: chat.test\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test\r\nExpect: 100-continue\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test \r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test \n\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test\nX-A: 1\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test\r\nOrigin: https://page.test\t\r\n\r\n",
            "GET / HTTP/1.1\r\nHost: chat.test\r\n folded: 1\r\n\r\n",
        ] {
            assert_eq!(look(request), Look::HandOn, "{request:?}");
        }
    }

    #[test]
    fn a_change_is_taken_only_from_the_site_and_with_a_plain_body() {
        let (hello, files) = site();
        let look = |request: &str| look(&hello, &files, true, request.as_bytes());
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
        for (path, headers) in [
            ("/api/consent", body.to_owned()),
            ("/api/consent", format!("Origin: null\r\n{body}")),
            (
                "/api/consent",
                format!("Origin: http://127.0.0.1:8765\r\n{body}"),
            ),
            ("/api/consent", format!("{ours}{ours}{body}")),
            ("/api/consent", format!("{ours}{body}Content-Length: 2\r\n")),
            (
                "/api/consent",
                format!("{ours}{body}Transfer-Encoding: chunked\r\n"),
            ),
            (
                "/api/consent",
                format!("{ours}{body}Expect: 100-continue\r\n"),
            ),
            ("/api/consent", format!("{ours}Content-Length: 2\r\n")),
            (
                "/api/consent",
                format!("{ours}{}", body.replace("json", "jsonp")),
            ),
            (
                "/api/consent",
                format!("{ours}{}", body.replace(": 2", ": +2")),
            ),
            (
                "/api/consent",
                format!("{ours}{}", body.replace(": 2", ": 0")),
            ),
            (
                "/api/consent",
                format!("{ours}{}", body.replace(": 2", ": 64001")),
            ),
            ("/api/consent?x", format!("{ours}{body}")),
            ("/api/me", format!("{ours}{body}")),
            ("/device/start", body.replace(": 2", ": 4097")),
        ] {
            assert_eq!(
                look(&post(path, &headers)),
                Look::HandOn,
                "{path} {headers:?}"
            );
        }
    }

    #[test]
    fn only_a_clean_handshake_of_a_computer_opens_a_socket() {
        let (hello, files) = site();
        let look = |target: &str, headers: &str| {
            let head = format!("GET {target} HTTP/1.1\r\nHost: chat.test\r\n{headers}\r\n");
            look(&hello, &files, true, head.as_bytes())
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
            let headers = format!("{good}{more}");
            assert_eq!(look(gateway::CHAT, &headers), Look::HandOn, "{more}");
        }
        assert_eq!(look(gateway::CHAT, ""), Look::HandOn);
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
            assert_eq!(look(&path, ""), Look::HandOn);
        }
        assert_eq!(look("/gateway/v1/chat/ws?a", good), Look::HandOn);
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
            assert_eq!(
                look(&hello, &files, true, &whole[..end]),
                Look::More,
                "{end}"
            );
        }
        assert_eq!(look(&hello, &files, true, b"PUT"), Look::HandOn);
        let long = [b"GET /".as_slice(), &[b'a'; LONGEST_LINE]].concat();
        assert_eq!(look(&hello, &files, true, &long), Look::HandOn);
        let many = [&whole[..16], &b"X-A: b\r\n".repeat(LARGEST_HEAD / 8)].concat();
        assert_eq!(look(&hello, &files, true, &many), Look::HandOn);
    }

    #[test]
    fn an_origin_said_twice_is_not_the_pages() {
        let (hello, files) = site();
        let twice = "Origin: https://page.test\r\n".repeat(2);
        let request = format!("GET / HTTP/1.1\r\nHost: chat.test\r\n{twice}\r\n");
        assert_eq!(
            look(&hello, &files, true, request.as_bytes()),
            own(true, false)
        );
    }
}
