//! Request and reply heads of HTTP/2 and HTTP/3. A request is written as HTTP/1.1, which `door` reads.

use http::{HeaderMap, HeaderValue, StatusCode, header, request};

/// The largest head of a request.
pub const LARGEST_HEAD: usize = 32 * 1024;
const LONGEST_LENGTH: usize = 10;

/// Headers of one connection, which no other may see.
fn of_connection(name: &str) -> bool {
    matches!(
        name,
        "connection" | "keep-alive" | "proxy-connection" | "te" | "transfer-encoding" | "upgrade"
    )
}

fn visible(bytes: &[u8]) -> bool {
    !bytes.is_empty() && bytes.iter().all(u8::is_ascii_graphic)
}

/// Writes an HTTP/2 or HTTP/3 request as an HTTP/1.1 one, or `None` when it is refused.
pub fn as_http1(request: &request::Parts) -> Option<Vec<u8>> {
    let method = request.method.as_str();
    if !(3..=16).contains(&method.len()) || !method.bytes().all(|byte| byte.is_ascii_uppercase()) {
        return None;
    }
    let target = request.uri.path_and_query()?.as_str();
    if !target.starts_with('/') || !visible(target.as_bytes()) {
        return None;
    }
    let mut hosts = request.headers.get_all(header::HOST).iter();
    let host = hosts.next().map(HeaderValue::as_bytes);
    if hosts.next().is_some() {
        return None;
    }
    let asked = request
        .uri
        .authority()
        .map(|authority| authority.as_str().as_bytes());
    let authority = asked.or(host)?;
    if host.is_some_and(|host| host != authority) || !visible(authority) {
        return None;
    }
    let mut head = Vec::with_capacity(1024);
    for part in [
        method.as_bytes(),
        b" ",
        target.as_bytes(),
        b" HTTP/1.1\r\nhost: ",
        authority,
        b"\r\n",
    ] {
        head.extend_from_slice(part);
    }
    let mut lengths = 0;
    let mut cookies: Vec<&[u8]> = Vec::new();
    for (name, value) in &request.headers {
        let value = value.as_bytes();
        match name.as_str() {
            "transfer-encoding" | "expect" => return None,
            "content-length" => {
                lengths += 1;
                let whole = !value.is_empty() && value.iter().all(u8::is_ascii_digit);
                if lengths > 1 || !whole || value.len() > LONGEST_LENGTH {
                    return None;
                }
            }
            "host" => continue,
            "cookie" => {
                cookies.push(value);
                continue;
            }
            name if of_connection(name) => continue,
            _ => {}
        }
        for part in [name.as_str().as_bytes(), b": ", value, b"\r\n"] {
            head.extend_from_slice(part);
        }
    }
    if !cookies.is_empty() {
        // Browsers send each cookie in a field of its own (RFC 9113 section 8.2.3).
        head.extend_from_slice(b"cookie: ");
        head.extend_from_slice(&cookies.join(&b"; "[..]));
        head.extend_from_slice(b"\r\n");
    }
    head.extend_from_slice(b"connection: close\r\n\r\n");
    Some(head)
}

/// How long a request says its body is.
pub fn length(request: &request::Parts) -> Option<u64> {
    let length = request.headers.get(header::CONTENT_LENGTH)?;
    length.to_str().ok()?.parse().ok()
}

/// A reply's head as HTTP/2 and HTTP/3 carry it.
#[derive(Debug)]
pub struct ReplyHead {
    pub status: StatusCode,
    pub headers: HeaderMap,
}

impl ReplyHead {
    /// A reply with nothing but its status.
    pub fn empty(status: StatusCode) -> Self {
        let mut headers = HeaderMap::new();
        headers.insert(header::CONTENT_LENGTH, HeaderValue::from_static("0"));
        Self { status, headers }
    }
}

#[cfg(test)]
mod tests {
    use http::Request;

    use super::*;

    fn asked(uri: &str, headers: &[(&str, &str)]) -> Option<String> {
        let mut request = Request::builder().method("GET").uri(uri);
        for (name, value) in headers {
            request = request.header(*name, *value);
        }
        let (parts, ()) = request.body(()).unwrap().into_parts();
        as_http1(&parts).map(|head| String::from_utf8(head).unwrap())
    }

    #[test]
    fn a_request_keeps_its_words_and_loses_what_belongs_to_the_connection() {
        let head = asked(
            "https://a.test/x?y=1%20#z",
            &[
                ("x-ok", "1"),
                ("te", "trailers"),
                ("cookie", "a=b"),
                ("x-too", "2"),
                ("cookie", "c=d; e=f"),
                ("upgrade", "h2c"),
            ],
        );
        assert_eq!(
            head.unwrap(),
            "GET /x?y=1%20 HTTP/1.1\r\nhost: a.test\r\nx-ok: 1\r\nx-too: 2\r\ncookie: a=b; c=d; e=f\r\nconnection: close\r\n\r\n"
        );
    }

    #[test]
    fn a_request_that_could_be_read_two_ways_is_refused() {
        for headers in [
            &[("host", "b.test")][..],
            &[("host", "a.test"), ("host", "a.test")],
            &[("content-length", "1"), ("content-length", "2")],
            &[("content-length", "+1")],
            &[("content-length", "12345678901")],
            &[("transfer-encoding", "chunked")],
            &[("expect", "100-continue")],
        ] {
            assert_eq!(asked("https://a.test/", headers), None, "{headers:?}");
        }
        assert_eq!(asked("/", &[]), None, "no host at all");
        assert!(asked("https://a.test/", &[("host", "a.test")]).is_some());
    }
}
