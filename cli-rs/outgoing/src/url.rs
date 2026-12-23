//! Web addresses in their parts, read as Python's `urlsplit` reads them.
use std::net::Ipv6Addr;
use unicode_normalization::UnicodeNormalization as _;

/// What stands in the place of the port is no port.
#[derive(Debug)]
pub struct NoPort;

/// An address in its parts, as Python's `urlsplit` gives them. What is absent is `None`.
pub struct Split {
    pub scheme: Option<String>,
    pub netloc: Option<String>,
    pub path: String,
    pub query: Option<String>,
    pub fragment: Option<String>,
}

fn is_control_or_space(c: char) -> bool {
    c <= ' '
}

pub fn split(address: &str) -> Option<Split> {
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

pub fn after_last_at(netloc: &str) -> &str {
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
pub fn ipv6(text: &str) -> bool {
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
    pub fn has_user(&self) -> bool {
        self.netloc.as_deref().is_some_and(|at| at.contains('@'))
    }

    /// The host and port as `urlsplit` gives them. An empty port counts as none.
    pub fn host_and_port(&self) -> (String, Option<&str>) {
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

    pub fn port(&self) -> Result<Option<u16>, NoPort> {
        let (_, port) = self.host_and_port();
        port.map(|port| {
            let digits = port.bytes().all(|byte| byte.is_ascii_digit());
            digits.then(|| port.parse().ok()).flatten().ok_or(NoPort)
        })
        .transpose()
    }

    pub fn joined(self) -> String {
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
