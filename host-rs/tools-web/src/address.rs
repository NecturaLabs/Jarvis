//! Web addresses, read as the Python client reads them.
//!
//! Two readers of one address must agree, or a check passes on one host and the request goes to
//! another. Here one checked `Target` is what is resolved, connected to and asked.

use std::net::{Ipv4Addr, Ipv6Addr};

use idna::{AsciiDenyList, uts46::DnsLength, uts46::Hyphens, uts46::Uts46};
use unicode_normalization::{UnicodeNormalization as _, char::is_combining_mark};

/// An address in its parts, as Python's `urlsplit` gives them. What is absent is `None`.
struct Split {
    scheme: Option<String>,
    netloc: Option<String>,
    path: String,
    query: Option<String>,
    fragment: Option<String>,
}

/// Why an address is not opened, by its name in `contracts/web.json`.
type Wrong = &'static str;

fn is_control_or_space(c: char) -> bool {
    c <= ' '
}

fn split(address: &str) -> Option<Split> {
    let mut rest: String = address
        .trim_start_matches(is_control_or_space)
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let mut scheme = None;
    if let Some((start, after)) = rest.split_once(':')
        && start.starts_with(|c: char| c.is_ascii_alphabetic())
        && start
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
    {
        scheme = Some(start.to_ascii_lowercase());
        rest = after.to_owned();
    }
    let mut netloc = None;
    if let Some(after) = rest.strip_prefix("//") {
        let end = after.find(['/', '?', '#']).unwrap_or(after.len());
        let (host, path) = after.split_at(end);
        let (open, close) = (host.contains('['), host.contains(']'));
        if open != close || (open && !brackets_hold_ipv6(host)) {
            return None;
        }
        netloc = Some(host.to_owned());
        rest = path.to_owned();
    }
    let mut fragment = None;
    if let Some((start, after)) = rest.split_once('#') {
        fragment = Some(after.to_owned());
        rest = start.to_owned();
    }
    let mut query = None;
    if let Some((start, after)) = rest.split_once('?') {
        query = Some(after.to_owned());
        rest = start.to_owned();
    }
    if netloc.as_deref().is_some_and(hides_a_delimiter) {
        return None;
    }
    Some(Split {
        scheme,
        netloc,
        path: rest,
        query,
        fragment,
    })
}

fn after_last_at(netloc: &str) -> &str {
    netloc.rsplit_once('@').map_or(netloc, |(_, host)| host)
}

fn brackets_hold_ipv6(netloc: &str) -> bool {
    let host = after_last_at(netloc);
    let Some((before, inside)) = host.split_once('[') else {
        return bracketed_host(host.split_once(':').map_or(host, |(host, _)| host));
    };
    let (host, port) = inside.split_once(']').unwrap_or((inside, ""));
    before.is_empty() && (port.is_empty() || port.starts_with(':')) && bracketed_host(host)
}

fn bracketed_host(host: &str) -> bool {
    if let Some(future) = host.strip_prefix(['v', 'V']) {
        return future.split_once('.').is_some_and(|(version, rest)| {
            !version.is_empty()
                && version.chars().all(|c| c.is_ascii_hexdigit())
                && !rest.is_empty()
                && !rest.contains('\n')
        });
    }
    ipv6(host)
}

/// Whether Python's `ipaddress` takes the text as an IPv6 address, which may name a zone.
fn ipv6(text: &str) -> bool {
    let (address, zone) = text
        .split_once('%')
        .map_or((text, None), |(address, zone)| (address, Some(zone)));
    zone.is_none_or(|zone| !zone.is_empty() && !zone.contains('%'))
        && address.parse::<Ipv6Addr>().is_ok()
}

/// Whether a character of the host is one of `/?#@:` in another form, such as U+2100 (a/c).
fn hides_a_delimiter(netloc: &str) -> bool {
    if netloc.is_ascii() {
        return false;
    }
    let shown: String = netloc
        .chars()
        .filter(|c| !matches!(c, '@' | ':' | '#' | '?'))
        .collect();
    let folded: String = shown.nfkc().collect();
    folded != shown && folded.contains(['/', '?', '#', '@', ':'])
}

impl Split {
    fn has_user(&self) -> bool {
        self.netloc.as_deref().is_some_and(|at| at.contains('@'))
    }

    /// The host and port as `urlsplit` gives them. An empty port counts as none.
    fn host_and_port(&self) -> (String, Option<&str>) {
        let place = after_last_at(self.netloc.as_deref().unwrap_or_default());
        let (host, port) = match place.split_once('[') {
            Some((_, inside)) => {
                let (host, rest) = inside.split_once(']').unwrap_or((inside, ""));
                (host, rest.split_once(':').map_or("", |(_, port)| port))
            }
            None => place.split_once(':').unwrap_or((place, "")),
        };
        let host = match host.split_once('%') {
            Some((name, zone)) => format!("{}%{zone}", name.to_lowercase()),
            None => host.to_lowercase(),
        };
        (host, (!port.is_empty()).then_some(port))
    }

    fn port(&self) -> Result<Option<u16>, ()> {
        let (_, port) = self.host_and_port();
        port.map(|port| {
            let digits = port.bytes().all(|byte| byte.is_ascii_digit());
            digits.then(|| port.parse().ok()).flatten().ok_or(())
        })
        .transpose()
    }

    fn joined(self) -> String {
        let mut whole = String::new();
        if let Some(scheme) = self.scheme.filter(|scheme| !scheme.is_empty()) {
            whole.push_str(&scheme);
            whole.push(':');
        }
        if let Some(netloc) = &self.netloc {
            whole.push_str("//");
            whole.push_str(netloc);
            if !self.path.is_empty() && !self.path.starts_with('/') {
                whole.push('/');
            }
        } else if self.path.starts_with("//") {
            whole.push_str("//");
        }
        whole.push_str(&self.path);
        for (mark, part) in [('?', &self.query), ('#', &self.fragment)] {
            if let Some(part) = part {
                whole.push(mark);
                whole.push_str(part);
            }
        }
        whole
    }
}

/// Whether a redirect's target can be made out at all, as strictly as the Python client reads one: an
/// address of another kind (`mailto:`) has no host to go to.
pub fn leads_somewhere(to: &str) -> bool {
    split(to).is_some_and(|parts| {
        let path = without_dots(&parts.path);
        let nowhere = parts.scheme.is_some()
            && parts.netloc.as_deref().unwrap_or_default().is_empty()
            && !path.is_empty()
            && !path.starts_with('/');
        !nowhere && Target::requested(to).is_some()
    })
}

/// The address that `to` means on the page at `from`, an `http` or `https` address.
pub fn join(from: &str, to: &str) -> Option<String> {
    if to.is_empty() {
        return Some(from.to_owned());
    }
    let base = split(from)?;
    let mut to_parts = split(to)?;
    if to_parts.scheme.is_some() && to_parts.scheme != base.scheme {
        return Some(to.to_owned());
    }
    to_parts.scheme = base.scheme;
    if to_parts.netloc.as_deref().is_some_and(|at| !at.is_empty()) {
        return Some(to_parts.joined());
    }
    to_parts.netloc = base.netloc;
    if to_parts.path.is_empty() {
        to_parts.path = base.path;
        if to_parts.query.is_none() {
            to_parts.query = base.query;
            to_parts.fragment = to_parts.fragment.or(base.fragment);
        }
        return Some(to_parts.joined());
    }
    to_parts.path = resolved(&base.path, &to_parts.path);
    Some(to_parts.joined())
}

fn resolved(base: &str, path: &str) -> String {
    let mut segments: Vec<&str> = Vec::new();
    if !path.starts_with('/') {
        segments.extend(base.split('/'));
        if segments.last().is_some_and(|last| !last.is_empty()) {
            segments.pop();
        }
    }
    segments.extend(path.split('/'));
    if !path.starts_with('/') && segments.len() > 2 {
        let last = segments.len() - 1;
        let mut at = 0;
        segments.retain(|segment| {
            at += 1;
            at == 1 || at == last + 1 || !segment.is_empty()
        });
    }
    let mut out: Vec<&str> = Vec::new();
    for segment in &segments {
        match *segment {
            ".." => {
                out.pop();
            }
            "." => {}
            segment => out.push(segment),
        }
    }
    if matches!(segments.last(), Some(&"." | &"..")) {
        out.push("");
    }
    let path = out.join("/");
    if path.is_empty() { "/".into() } else { path }
}

/// What a request goes to: an `http` or `https` address, checked and with everything escaped.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Target {
    pub secure: bool,
    /// In ASCII and lower case. An IPv6 address stands without its brackets.
    pub host: String,
    pub port: u16,
    /// The path with its query.
    pub path: String,
}

impl Target {
    /// Reads an address Jarvis may open: `http` or `https`, no user name, a standard port.
    pub fn read(address: &str) -> Result<Self, Wrong> {
        let parts = split(address).ok_or("invalid")?;
        let port = parts.port().map_err(|()| "invalid")?;
        let read = Self::requested(address).ok_or("invalid")?;
        if !matches!(parts.scheme.as_deref(), Some("http" | "https"))
            || parts.host_and_port().0.is_empty()
        {
            return Err("scheme");
        }
        if parts.has_user() {
            return Err("user");
        }
        if !matches!(port, None | Some(80 | 443)) {
            return Err("port");
        }
        read.ok_or("unread")
    }

    /// The address of a service on this PC, which may be on any port.
    pub fn of_service(address: &str) -> Option<Self> {
        let parts = split(address).filter(|parts| !parts.has_user())?;
        parts.port().ok()?;
        Self::requested(address)?
    }

    /// Reads an address as it is requested, or `None` when no request can be made of it. Inside,
    /// `None` is an address that is well formed but has no host, no possible port or another scheme.
    fn requested(address: &str) -> Option<Option<Self>> {
        if address.chars().count() > 65_536 || address.chars().any(|c| c.is_ascii_control()) {
            return None;
        }
        let scheme_end = address.find([':', '/', '?', '#']).unwrap_or(0);
        let scheme = address[scheme_end..]
            .starts_with(':')
            .then(|| address[..scheme_end].to_lowercase())
            .filter(|scheme| {
                // A colon with nothing before it is skipped.
                scheme.is_empty()
                    || scheme.starts_with(|c: char| c.is_ascii_alphabetic())
                        && scheme
                            .chars()
                            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '+' | '-' | '.'))
            });
        let rest = match &scheme {
            Some(_) => &address[scheme_end + 1..],
            None => address,
        };
        let (place, rest) = match rest.strip_prefix("//") {
            Some(after) => after.split_at(after.find(['/', '?', '#']).unwrap_or(after.len())),
            None => ("", rest),
        };
        let named = place
            .rsplit_once('@')
            .is_some_and(|(user, _)| !user.is_empty());
        let place = after_last_at(place);
        let (host, port) = if place.starts_with('[')
            && let Some(close) = place.rfind(']')
        {
            place.split_at(close + 1)
        } else {
            place.split_at(place.find(':').unwrap_or(place.len()))
        };
        let host = ascii_host(host)?;
        let port = port.strip_prefix(':').unwrap_or(port);
        let port = match port {
            "" => None,
            port if !whole_number(port) => return None,
            port => Some(port),
        };
        // Without a scheme or a host, a path like these would be read as one of them.
        if scheme.as_deref().unwrap_or_default().is_empty()
            && !(named || port.is_some() || !host.is_empty())
            && (rest.starts_with("//") || rest.starts_with(':'))
        {
            return None;
        }
        let secure = match scheme.as_deref() {
            Some("http") => false,
            Some("https") => true,
            _ => return Some(None),
        };
        let port = port.map_or(Ok(if secure { 443 } else { 80 }), str::parse);
        let (false, Ok(port)) = (host.is_empty(), port) else {
            return Some(None);
        };
        let rest = rest.split_once('#').map_or(rest, |(rest, _)| rest);
        let (path, query) = rest
            .split_once('?')
            .map_or((rest, None), |(path, query)| (path, Some(query)));
        let mut whole = escaped(&without_dots(path), |c| {
            !matches!(c, ' ' | '"' | '#' | '<' | '>' | '?' | '`' | '{' | '}')
        });
        if whole.is_empty() {
            whole.push('/');
        }
        if let Some(query) = query {
            whole.push('?');
            whole.push_str(&escaped(query, |c| {
                !matches!(c, ' ' | '"' | '#' | '<' | '>')
            }));
        }
        Some(Some(Self {
            secure,
            host,
            port,
            path: whole,
        }))
    }

    /// The host as it stands in an address, with a port that is not the scheme's own.
    pub fn authority(&self) -> String {
        let host = if self.host.contains(':') {
            format!("[{}]", self.host)
        } else {
            self.host.clone()
        };
        if self.port == if self.secure { 443 } else { 80 } {
            host
        } else {
            format!("{host}:{}", self.port)
        }
    }

    pub fn whole(&self) -> String {
        let scheme = if self.secure { "https" } else { "http" };
        format!("{scheme}://{}{}", self.authority(), self.path)
    }
}

/// Whether Python's `int` takes the text. A number that is no port is refused later, as one.
fn whole_number(text: &str) -> bool {
    let text = text.trim();
    let digits = text.strip_prefix(['+', '-']).unwrap_or(text);
    let mut parts = digits.split('_');
    parts.all(|part| !part.is_empty() && part.chars().all(char::is_numeric))
}

/// The host in ASCII, or `None` when it cannot be one.
fn ascii_host(host: &str) -> Option<String> {
    let numbers = host.split('.').collect::<Vec<_>>();
    if numbers.len() == 4
        && numbers
            .iter()
            .all(|part| !part.is_empty() && part.bytes().all(|byte| byte.is_ascii_digit()))
    {
        return host.parse::<Ipv4Addr>().is_ok().then(|| host.to_owned());
    }
    if let Some(inside) = host
        .strip_prefix('[')
        .and_then(|host| host.strip_suffix(']'))
    {
        return ipv6(inside).then(|| inside.to_owned());
    }
    let lower = host.to_lowercase();
    if !letters_only(&lower) {
        return None;
    }
    if lower.is_ascii() {
        if lower.starts_with("xn--") {
            shown(&lower)?;
        }
        return Some(escaped(&lower, |c| {
            matches!(
                c,
                '!' | '$' | '&' | '\'' | '(' | ')' | '*' | '+' | ',' | ';' | '='
            ) || matches!(c, '"' | '`' | '{' | '}' | '%' | '|' | '\\')
        }));
    }
    let ascii = Uts46::new()
        .to_ascii(
            lower.as_bytes(),
            AsciiDenyList::STD3,
            Hyphens::Check,
            DnsLength::VerifyAllowRootDot,
        )
        .ok()?;
    // A host is taken as written: one that only becomes a name when its letters are replaced (a
    // full-width `ａ`, an invisible character) is refused. Only the four full stops are one.
    let written: String = lower
        .chars()
        .map(|c| {
            if matches!(c, '。' | '．' | '｡') {
                '.'
            } else {
                c
            }
        })
        .collect();
    (shown(&ascii)? == written || ascii == written).then(|| ascii.into_owned())
}

/// Whether what is not ASCII in a host is letters, digits, marks on them and joiners, and no symbol or
/// emoji. The raised dot is one between two `l`, as Catalan writes it.
fn letters_only(host: &str) -> bool {
    host.char_indices().all(|(at, c)| {
        c.is_ascii()
            || matches!(c, '。' | '．' | '｡' | '\u{200c}' | '\u{200d}')
            || c.is_alphanumeric()
            || is_combining_mark(c)
            || (c == '·' && host[..at].ends_with('l') && host[at + c.len_utf8()..].starts_with('l'))
    })
}

/// A host with its `xn--` parts in letters, or `None` when one is broken.
fn shown(host: &str) -> Option<String> {
    let (name, valid) =
        Uts46::new().to_unicode(host.as_bytes(), AsciiDenyList::STD3, Hyphens::Check);
    (valid.is_ok() && letters_only(&name)).then(|| name.into_owned())
}

fn without_dots(path: &str) -> String {
    if !path.split('/').any(|part| matches!(part, "." | "..")) {
        return path.to_owned();
    }
    let mut out: Vec<&str> = Vec::new();
    for part in path.split('/') {
        match part {
            "." => {}
            ".." => {
                if !matches!(out[..], [] | [""]) {
                    out.pop();
                }
            }
            part => out.push(part),
        }
    }
    out.join("/")
}

/// Escapes what is neither printable ASCII that `keeps` takes nor already escaped.
fn escaped(text: &str, keeps: impl Fn(char) -> bool) -> String {
    let mut out = String::with_capacity(text.len());
    let bytes = text.as_bytes();
    let hex = |at: usize| bytes.get(at).is_some_and(u8::is_ascii_hexdigit);
    for (at, c) in text.char_indices() {
        let plain = c.is_ascii_alphanumeric() || matches!(c, '-' | '.' | '_' | '~');
        if plain || (c == '%' && hex(at + 1) && hex(at + 2)) || (c.is_ascii_graphic() && keeps(c)) {
            out.push(c);
        } else {
            for byte in c.encode_utf8(&mut [0; 4]).bytes() {
                out.push_str(&format!("%{byte:02X}"));
            }
        }
    }
    out
}

/// Whether a search result's address is one a page can be read at.
pub fn openable(address: &str) -> bool {
    split(address).is_some_and(|parts| {
        let user = parts
            .netloc
            .as_deref()
            .and_then(|netloc| netloc.rsplit_once('@'));
        let named = user.is_some_and(|(user, _)| !user.is_empty() && !user.starts_with(':'));
        matches!(parts.scheme.as_deref(), Some("http" | "https"))
            && !parts.host_and_port().0.is_empty()
            && !named
    })
}

/// Whether a picture's address is one the page reader may fetch: on a standard port too.
pub fn fetchable(address: &str) -> bool {
    openable(address)
        && split(address).is_some_and(|parts| matches!(parts.port(), Ok(None | Some(80 | 443))))
}

/// The host of an address, or "" when it has none.
pub fn host(address: &str) -> String {
    split(address).map_or_else(String::new, |parts| parts.host_and_port().0)
}
