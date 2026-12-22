//! Which requests this program answers itself, and those answers.

use std::{io, mem, sync::Arc, time::Duration};

use bytes::Bytes;
use tokio::{
    net::UnixStream,
    sync::{Semaphore, SemaphorePermit},
};

use crate::{
    files::Files,
    head::LARGEST_HEAD,
    link::{Hello, Link},
    told::Told,
};

const STATUS: &str = "/api/status";
/// Far past what the connections allow: it only counts, so that the last requests can be awaited.
const REQUESTS: u32 = 1 << 20;
/// A longer first line, or more headers, is for the Python server to refuse.
const LONGEST_LINE: usize = 8 * 1024;
const MOST_HEADERS: usize = 64;

/// A request for something this program serves, from a site address it answers to.
#[derive(Debug, PartialEq)]
pub struct Wanted {
    path: String,
    secure: bool,
    from_page: bool,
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

/// An answer of this program: its headers in order, and its body.
#[derive(Debug)]
pub struct Reply {
    pub headers: Vec<(&'static str, String)>,
    pub body: Bytes,
}

pub struct Door {
    hello: Hello,
    files: Files,
    link: Arc<Link>,
    requests: Semaphore,
}

impl Door {
    pub fn new(mut hello: Hello, link: Arc<Link>) -> Self {
        let files = Files::new(mem::take(&mut hello.assets));
        Self {
            hello,
            files,
            link,
            requests: Semaphore::new(REQUESTS as usize),
        }
    }

    pub fn largest_body(&self) -> usize {
        self.hello.largest_body
    }

    /// Counts a request as under way until the permit is dropped.
    pub async fn enter(&self) -> Option<SemaphorePermit<'_>> {
        self.requests.acquire().await.ok()
    }

    /// Waits until no request is under way, for `longest` at most.
    pub async fn finish(&self, longest: Duration) {
        let _ = tokio::time::timeout(longest, self.requests.acquire_many(REQUESTS)).await;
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
    /// Only a request that both servers would read the same way is this program's: a plain `GET`
    /// of an address it serves, whole, from a host of the site. Anything else is handed on as it
    /// came, so its answer cannot differ.
    pub fn look(&self, read: &[u8]) -> Look {
        look(&self.hello, &self.files, read)
    }

    /// The answer to a request `look` gave this program, or `None` when it has none after all.
    pub async fn answer(&self, wanted: &Wanted) -> Option<Reply> {
        if wanted.path == STATUS {
            let status = self.link.status().await?;
            return Some(self.reply(wanted, "application/json", status));
        }
        let (kind, body) = self.files.read(&wanted.path).await.ok()?;
        Some(self.reply(wanted, kind, body))
    }

    fn reply(&self, wanted: &Wanted, kind: &str, body: Bytes) -> Reply {
        let hello = &self.hello;
        let mut headers = vec![
            ("Content-Type", kind.to_owned()),
            ("Cache-Control", "no-store".to_owned()),
            ("X-Content-Type-Options", "nosniff".to_owned()),
            (
                "Content-Security-Policy",
                hello.content_security_policy.clone(),
            ),
            ("Referrer-Policy", "no-referrer".to_owned()),
            ("Permissions-Policy", hello.permissions_policy.clone()),
            ("Connection", "close".to_owned()),
        ];
        if wanted.secure {
            headers.push(("Strict-Transport-Security", "max-age=86400".to_owned()));
        }
        if wanted.from_page {
            headers.push(("Access-Control-Allow-Origin", hello.page.clone()));
            headers.push(("Access-Control-Allow-Credentials", "true".to_owned()));
            headers.push(("Vary", "Origin".to_owned()));
        }
        headers.push(("Content-Length", body.len().to_string()));
        if let Some(tls) = &hello.tls {
            headers.push(("Alt-Svc", tls.alt_svc.clone()));
        }
        Reply { headers, body }
    }
}

fn look(hello: &Hello, files: &Files, read: &[u8]) -> Look {
    const START: &[u8] = b"GET /";
    if !read.starts_with(&START[..read.len().min(START.len())]) {
        return Look::HandOn;
    }
    let Some(end) = read.iter().position(|byte| *byte == b'\n') else {
        return if read.len() > LONGEST_LINE {
            Look::HandOn
        } else {
            Look::More
        };
    };
    let target = read[..end]
        .strip_prefix(b"GET ")
        .and_then(|line| line.strip_suffix(b" HTTP/1.1\r"))
        .filter(|target| target.iter().all(u8::is_ascii_graphic))
        .and_then(|target| std::str::from_utf8(target).ok());
    let Some(path) = target.and_then(|target| target.split(['?', '#']).next()) else {
        return Look::HandOn;
    };
    if path != STATUS && !files.has(path) {
        return Look::HandOn;
    }
    // The parser drops a space at the end of a line, which the Python server takes for part of the
    // value, and it lets a line end in a bare line feed.
    let is_odd = |bytes: &[u8]| match bytes {
        [b' ' | b'\t', b'\r'] => true,
        [before, b'\n'] => *before != b'\r',
        _ => false,
    };
    if read.windows(2).any(is_odd) {
        return Look::HandOn;
    }
    if !read.windows(4).any(|bytes| bytes == b"\r\n\r\n") {
        return if read.len() > LARGEST_HEAD {
            Look::HandOn
        } else {
            Look::More
        };
    }
    let mut headers = [httparse::EMPTY_HEADER; MOST_HEADERS];
    let mut request = httparse::Request::new(&mut headers);
    if !matches!(request.parse(read), Ok(httparse::Status::Complete(_))) {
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
    let secure = hello
        .hosts
        .iter()
        .find_map(|(known, secure)| (known.as_bytes() == host).then_some(*secure));
    match secure {
        Some(secure) if all("expect").is_empty() => Look::Own(Wanted {
            path: path.to_owned(),
            secure,
            from_page: !hello.page.is_empty() && all("origin") == [hello.page.as_bytes()],
        }),
        _ => Look::HandOn,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn site() -> (Hello, Files) {
        let mut hello: Hello = serde_json::from_value(serde_json::json!({
            "hosts": [["chat.test", true], ["127.0.0.1:8765", false]],
            "page": "https://page.test",
            "content_security_policy": "", "permissions_policy": "",
            "assets": {"/": ["/ui/index.html", "text/html"]},
            "connections": 1, "largest_body": 1, "tls": null, "log_level": "INFO",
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
        for request in [
            "HEAD / HTTP/1.1\r\nHost: chat.test\r\n\r\n",
            "GET /api/me HTTP/1.1\r\n",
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
    fn a_request_is_read_no_further_than_it_takes_to_decide() {
        let (hello, files) = site();
        let whole = b"GET / HTTP/1.1\r\nHost: chat.test\r\n\r\n";
        for end in 0..whole.len() {
            assert_eq!(look(&hello, &files, &whole[..end]), Look::More, "{end}");
        }
        assert_eq!(look(&hello, &files, b"POST"), Look::HandOn);
        let long = [b"GET /".as_slice(), &[b'a'; LONGEST_LINE]].concat();
        assert_eq!(look(&hello, &files, &long), Look::HandOn);
        let many = [&whole[..16], &b"X-A: b\r\n".repeat(LARGEST_HEAD / 8)].concat();
        assert_eq!(look(&hello, &files, &many), Look::HandOn);
    }

    #[test]
    fn an_origin_said_twice_is_not_the_pages() {
        let (hello, files) = site();
        let twice = "Origin: https://page.test\r\n".repeat(2);
        let request = format!("GET / HTTP/1.1\r\nHost: chat.test\r\n{twice}\r\n");
        assert_eq!(look(&hello, &files, request.as_bytes()), own(true, false));
    }
}
