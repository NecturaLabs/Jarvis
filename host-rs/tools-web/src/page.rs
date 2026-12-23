//! Fetching one page, picture or file: every redirect checked, a size and a time.

use std::sync::{Mutex, PoisonError};

use cookie_store::{CookieStore, RawCookie};
use http::{HeaderMap, HeaderValue, StatusCode, header};
use tokio::time::{Instant, timeout_at};
use url::Url;

use crate::{
    address::{Target, join, leads_somewhere},
    body::{self, Fault},
    client::{Answer, Client, Manner, Trouble, words},
    facts::{FACTS, say, seconds},
    wire::Later,
};

/// Cookies of one reader: a site that sets one and sends the reader on expects it back.
pub type Cookies = Mutex<CookieStore>;

/// Asked before a redirect is followed: whoever keeps the conversation knows which sites refused.
pub trait Gate: Send + Sync {
    fn may_open<'a>(&'a self, address: &'a str) -> Later<'a, bool>;
}

/// The largest thing any caller may ask for: a picture, and the byte that shows it is larger.
const LARGEST: usize = 8_000_001;
const PICTURES: [&str; 5] = jarvis_contracts::CHOICES.at("picture_type").names();
const PAGES: [&str; 6] = [
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/markdown",
    "text/x-markdown",
    "application/json",
];

pub struct Ask<'a> {
    pub address: &'a str,
    pub picture: bool,
    /// The most bytes of the body to read. The rest is left out.
    pub limit: usize,
}

pub struct Fetched {
    /// Where the last redirect led.
    pub address: String,
    /// The type of the content. One sent without a type is told by its first bytes.
    pub kind: String,
    /// The whole `Content-Type`, which may name the text's encoding.
    pub content_type: String,
    pub data: Vec<u8>,
}

/// Why a page was not read, in words for the model.
#[derive(Debug)]
pub struct Failed {
    pub words: String,
    /// The site's answer, or 0 when it gave none.
    pub status: u16,
    /// Who gave it.
    pub address: String,
    /// The site speaks only TLS that this program does not know.
    pub no_shared_tls: bool,
}

impl Failed {
    fn because(name: &str) -> Self {
        Self {
            words: say("page", name, &[]),
            status: 0,
            address: String::new(),
            no_shared_tls: false,
        }
    }

    fn status(status: StatusCode, address: String) -> Self {
        Self {
            words: say("page", "status", &[("status", status.as_str())]),
            status: status.as_u16(),
            address,
            no_shared_tls: false,
        }
    }
}

/// Fetches `ask.address`, following a few redirects one checked step at a time.
pub async fn fetch(
    client: &Client,
    cookies: &Cookies,
    ask: Ask<'_>,
    gate: &dyn Gate,
) -> Result<Fetched, Failed> {
    let until = Instant::now() + seconds(FACTS.limits.page_s);
    let step = steps(client, cookies, ask, gate);
    timeout_at(until, step)
        .await
        .unwrap_or_else(|_| Err(Failed::because("slow")))
}

async fn steps(
    client: &Client,
    cookies: &Cookies,
    ask: Ask<'_>,
    gate: &dyn Gate,
) -> Result<Fetched, Failed> {
    let mut address = ask.address.to_owned();
    let accept = if ask.picture {
        PICTURES.join(",")
    } else {
        FACTS.accept.clone()
    };
    for _ in 0..=FACTS.limits.redirects {
        let target = Target::read(&address).map_err(Failed::because)?;
        let mut answer = request(client, cookies, &target, &accept).await?;
        match answer.status {
            StatusCode::MOVED_PERMANENTLY
            | StatusCode::FOUND
            | StatusCode::SEE_OTHER
            | StatusCode::TEMPORARY_REDIRECT
            | StatusCode::PERMANENT_REDIRECT => {
                if answer.header(header::LOCATION).is_empty() {
                    return Err(Failed::because("nowhere"));
                }
                address = onward(&answer, &address, gate).await?;
            }
            StatusCode::OK => return read(&mut answer, address, &ask).await,
            other => return Err(Failed::status(other, address)),
        }
    }
    Err(Failed::because("redirects"))
}

/// Fetches a file of any type: the whole of it, or an error when it has more than `limit` bytes.
///
/// No cookie goes along, also none that a site on the way there set. Each step has its time for the whole
/// answer, and the body its own within that.
pub async fn download(
    client: &Client,
    address: &str,
    limit: usize,
    gate: &dyn Gate,
) -> Result<Vec<u8>, Failed> {
    let mut address = address.to_owned();
    for _ in 0..=FACTS.limits.redirects {
        let target = Target::read(&address).map_err(Failed::because)?;
        let until = Instant::now() + 2 * seconds(FACTS.limits.answer_s);
        let cookies = Cookies::default();
        let answer = timeout_at(until, request(client, &cookies, &target, "*/*")).await;
        let mut answer = answer.map_err(|_| Failed::because("slow"))??;
        if answer.status.is_redirection() && answer.headers.contains_key(header::LOCATION) {
            address = onward(&answer, &address, gate).await?;
            continue;
        }
        if !answer.status.is_success() {
            return Err(Failed::status(answer.status, address));
        }
        let until = until.min(Instant::now() + seconds(FACTS.limits.answer_s));
        let body = timeout_at(until, body::whole(&mut answer, limit + 1)).await;
        let body = body.map_err(|_| Failed::because("slow"))?;
        return body
            .map_err(|fault| unread(&fault))
            .and_then(|body| match body.len() {
                size if size > limit => Err(Failed::because("unread")),
                _ => Ok(body),
            });
    }
    Err(Failed::because("redirects"))
}

/// Where a redirect leads, if it may be opened.
async fn onward(answer: &Answer, from: &str, gate: &dyn Gate) -> Result<String, Failed> {
    let address = Some(answer.header(header::LOCATION))
        .filter(|to| to.is_empty() || leads_somewhere(to))
        .and_then(|to| join(from, &to))
        .ok_or_else(|| Failed::because("unread"))?;
    Target::read(&address).map_err(Failed::because)?;
    if gate.may_open(&address).await {
        return Ok(address);
    }
    Err(Failed {
        status: StatusCode::FORBIDDEN.as_u16(),
        address,
        ..Failed::because("refused_earlier")
    })
}

async fn request(
    client: &Client,
    cookies: &Cookies,
    target: &Target,
    accept: &str,
) -> Result<Answer, Failed> {
    let mut headers = HeaderMap::new();
    let from = Url::parse(&target.whole()).ok();
    if let Ok(accept) = HeaderValue::from_str(accept) {
        headers.insert(header::ACCEPT, accept);
    }
    if let Some(kept) = from.as_ref().and_then(|from| kept(cookies, from)) {
        headers.insert(header::COOKIE, kept);
    }
    let answer = client
        .get(target, &headers, Manner::public())
        .await
        .map_err(|trouble| failed(&trouble))?;
    if let Some(from) = from {
        let set = answer.headers.get_all(header::SET_COOKIE).iter();
        let set = set
            .filter_map(|cookie| RawCookie::parse(words(cookie)).ok())
            .filter(|cookie| !for_a_top_level_domain(cookie));
        lock(cookies).store_response_cookies(set, &from);
    }
    Ok(answer)
}

/// Whether a cookie asks to be sent to every site of `com`, say, which no site may ask.
fn for_a_top_level_domain(cookie: &RawCookie<'_>) -> bool {
    cookie
        .domain()
        .is_some_and(|domain| !domain.trim_matches('.').contains('.'))
}

fn lock(cookies: &Cookies) -> std::sync::MutexGuard<'_, CookieStore> {
    cookies.lock().unwrap_or_else(PoisonError::into_inner)
}

fn kept(cookies: &Cookies, to: &Url) -> Option<HeaderValue> {
    let cookies = lock(cookies);
    let pairs: Vec<String> = cookies
        .get_request_values(to)
        .map(|(name, value)| format!("{name}={value}"))
        .collect();
    HeaderValue::from_str(&pairs.join("; "))
        .ok()
        .filter(|header| !header.is_empty())
}

fn failed(trouble: &Trouble) -> Failed {
    let mut failed = Failed::because(match trouble {
        Trouble::Refused(_) | Trouble::Unreachable | Trouble::NoSharedTls => "unreachable",
        Trouble::Slow => "slow",
        Trouble::Unreadable => "unread",
    });
    failed.no_shared_tls = matches!(trouble, Trouble::NoSharedTls);
    failed
}

fn unread(fault: &Fault) -> Failed {
    match fault {
        Fault::Trouble(trouble) => failed(trouble),
        Fault::UnknownCompression => Failed::because("compression"),
        Fault::BrokenCompression => Failed::because("broken"),
    }
}

async fn read(answer: &mut Answer, address: String, ask: &Ask<'_>) -> Result<Fetched, Failed> {
    let content_type = answer.header(header::CONTENT_TYPE);
    let start = content_type.split(';').next().unwrap_or_default();
    let mut kind = start.trim().to_lowercase();
    let kinds: &[&str] = if ask.picture { &PICTURES } else { &PAGES };
    let unnamed = kind.is_empty() && !ask.picture;
    let other = if ask.picture {
        "not_picture"
    } else {
        "not_page"
    };
    if !unnamed && !kinds.contains(&kind.as_str()) {
        return Err(Failed::because(other));
    }
    let data = body::read(answer, ask.limit.min(LARGEST))
        .await
        .map_err(|fault| unread(&fault))?;
    if unnamed {
        kind = told_by_start(&data)
            .ok_or_else(|| Failed::because(other))?
            .to_owned();
    }
    Ok(Fetched {
        address,
        kind,
        content_type,
        data,
    })
}

/// What a body sent without a type is, as a browser tells it: HTML, text, or neither.
fn told_by_start(data: &[u8]) -> Option<&'static str> {
    const TAGS: [&[u8]; 8] = [
        b"<!doctype html",
        b"<html",
        b"<head",
        b"<body",
        b"<title",
        b"<!--",
        b"<div",
        b"<p",
    ];
    let mut head = &data[..data.len().min(512)];
    for mark in [&b"\xef\xbb\xbf"[..], b"\xff\xfe", b"\xfe\xff"] {
        head = head.strip_prefix(mark).unwrap_or(head);
    }
    let blank = |byte: &u8| matches!(byte, b' ' | b'\t' | b'\r' | b'\n' | 0x0c);
    let start = &head[head.iter().take_while(|byte| blank(byte)).count()..];
    if TAGS.iter().any(|tag| {
        start
            .get(..tag.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(tag))
    }) {
        return Some("text/html");
    }
    let binary = |byte: &u8| matches!(byte, 0..=8 | 0x0b | 0x0e..=0x1a | 0x1c..=0x1f);
    (!head.iter().any(binary)).then_some("text/plain")
}
