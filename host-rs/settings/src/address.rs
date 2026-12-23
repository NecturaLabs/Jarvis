//! Which web addresses a setting may name, read as Python's `urlsplit` reads them.

use std::net::{IpAddr, Ipv6Addr};

use jarvis_program::address::{is_loopback, is_private, is_tailscale};
use unicode_normalization::UnicodeNormalization as _;

use crate::{
    definition::DEFINITION,
    words::{has_control, quoted},
};

type Refused = String;

fn say(name: &str) -> Refused {
    DEFINITION.say(name, &[])
}

/// The parts of an address that the rules look at.
struct Parts<'a> {
    scheme: String,
    host: String,
    netloc: &'a str,
    port: Result<Option<u16>, Refused>,
    path: &'a str,
    has_query: bool,
    has_fragment: bool,
}

impl<'a> Parts<'a> {
    /// `url` has no tab or line end in it, which Python leaves out.
    fn of(url: &'a str) -> Result<Self, Refused> {
        let url = url.trim_start_matches(|letter: char| letter <= ' ');
        let (scheme, rest) = match url.split_once(':') {
            Some((scheme, rest)) if is_scheme(scheme) => (scheme.to_lowercase(), rest),
            _ => (String::new(), url),
        };
        let (netloc, rest) = match rest.strip_prefix("//") {
            Some(rest) => rest.split_at(rest.find(['/', '?', '#']).unwrap_or(rest.len())),
            None => ("", rest),
        };
        if netloc.contains('[') != netloc.contains(']') {
            return Err(say("url_ipv6"));
        }
        // A letter such as `℀` would become a slash where the address is used.
        let letters: String = netloc
            .chars()
            .filter(|letter| !"@:#?".contains(*letter))
            .collect();
        let used: String = letters.nfkc().collect();
        if used != letters && used.contains(['/', '?', '#', '@', ':']) {
            return Err(DEFINITION.say("url_letters", &[("netloc", &quoted(netloc))]));
        }
        let (rest, fragment) = rest.split_once('#').unwrap_or((rest, ""));
        let (path, query) = rest.split_once('?').unwrap_or((rest, ""));
        let place = netloc.rsplit('@').next().unwrap_or_default();
        let (host, port) = match place.split_once('[') {
            Some((before, inside)) => {
                let (host, after) = inside.split_once(']').unwrap_or((inside, ""));
                // Nothing may stand around the brackets: `[::1].example.com` is not this computer.
                let port = match after.strip_prefix(':') {
                    Some(port) => port,
                    None if after.is_empty() => "",
                    None => return Err(say("url_ipv6")),
                };
                if !before.is_empty() {
                    return Err(say("url_ipv6"));
                }
                match address_of(host) {
                    Some(IpAddr::V6(_)) => (host, port),
                    Some(IpAddr::V4(_)) => return Err(say("url_bracket_ipv4")),
                    None => {
                        let host = quoted(host);
                        return Err(DEFINITION.say("url_bracket_name", &[("host", &host)]));
                    }
                }
            }
            None => place.split_once(':').unwrap_or((place, "")),
        };
        Ok(Self {
            scheme,
            host: host.to_lowercase(),
            netloc,
            port: port_of(port),
            path,
            has_query: !query.is_empty(),
            has_fragment: !fragment.is_empty(),
        })
    }

    fn has_login(&self) -> bool {
        self.netloc.contains('@')
    }

    /// The host as it stands in an address: IPv6 has brackets there.
    fn authority(&self) -> String {
        if self.host.contains(':') {
            format!("[{}]", self.host)
        } else {
            self.host.clone()
        }
    }
}

/// An address as Python reads it: one of IPv6 may name the link it is on (`fe80::1%eth0`).
fn address_of(host: &str) -> Option<IpAddr> {
    match host.split_once('%') {
        Some((six, link)) if !link.is_empty() && !link.contains('%') => {
            six.parse::<Ipv6Addr>().ok().map(IpAddr::V6)
        }
        _ => host.parse().ok(),
    }
}

fn is_scheme(word: &str) -> bool {
    word.starts_with(|first: char| first.is_ascii_alphabetic())
        && word
            .chars()
            .all(|letter| letter.is_ascii_alphanumeric() || "+-.".contains(letter))
}

fn port_of(port: &str) -> Result<Option<u16>, Refused> {
    if port.is_empty() {
        return Ok(None);
    }
    if !port.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err(DEFINITION.say("url_port", &[("port", &quoted(port))]));
    }
    let number = port.parse().map(Some);
    number.map_err(|_| say("url_port_range"))
}

/// Whether `path` is empty or made of plain names.
fn is_plain_path(path: &str) -> bool {
    let plain = |part: &str| {
        !part.is_empty()
            && part
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b"_.~-".contains(&byte))
    };
    match path.strip_prefix('/') {
        None => path.is_empty(),
        Some("") => true,
        Some(rest) => rest.strip_suffix('/').unwrap_or(rest).split('/').all(plain),
    }
}

/// One part of a host name.
fn is_label(label: &str) -> bool {
    label.len() <= 63
        && !label.starts_with('-')
        && !label.ends_with('-')
        && !label.is_empty()
        && label
            .bytes()
            .all(|byte| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'-'))
}

/// Whether `host` is an address, not a name, on this computer or a private network.
pub fn is_private_address(host: &str) -> bool {
    host.parse().is_ok_and(is_private)
}

/// Whether `host` is this computer.
pub fn is_this_computer(host: &str) -> bool {
    host == "localhost" || host.parse().is_ok_and(is_loopback)
}

/// An address of this computer, or nothing.
pub fn local(url: &str) -> Result<(), Refused> {
    if url.is_empty() {
        return Ok(());
    }
    if has_control(url) {
        return Err(say("no_control"));
    }
    let parts = Parts::of(url)?;
    if parts.has_login() {
        return Err(say("local_url_password"));
    }
    let here = matches!(parts.host.as_str(), "127.0.0.1" | "localhost" | "::1");
    if !matches!(parts.scheme.as_str(), "http" | "https") || !here {
        return Err(say("local_url"));
    }
    Ok(())
}

/// The model server of another computer.
pub fn remote(url: &str, allow_plain_http: bool) -> Result<(), Refused> {
    if has_control(url) {
        return Err(say("no_control"));
    }
    let bad = || say("remote_port");
    let parts = Parts::of(url).map_err(|_| bad())?;
    let port = parts.port.clone().map_err(|_| bad())?;
    let host = parts.host.as_str();
    let whole = match port {
        Some(port) => format!("{}:{port}", parts.authority()),
        None => parts.authority(),
    };
    if !(url.starts_with("http://") || url.starts_with("https://"))
        || host.is_empty()
        || port == Some(0)
        || parts.netloc.to_lowercase() != whole
    {
        return Err(say("remote_url"));
    }
    if url.contains(['?', '#'])
        || !is_plain_path(parts.path)
        || parts.path.split('/').any(|part| matches!(part, "." | ".."))
    {
        return Err(say("remote_path"));
    }
    let plain = parts.scheme == "http";
    if address_of(host).is_some() {
        if !is_private_address(host) {
            return Err(say("remote_private"));
        }
    } else {
        let name = host.strip_suffix('.').unwrap_or(host);
        let last = name.rsplit('.').next().unwrap_or_default();
        let is_name =
            name.split('.').all(is_label) && !last.bytes().all(|byte| byte.is_ascii_digit());
        if !is_name || (plain && host != "localhost") {
            return Err(say("remote_name"));
        }
    }
    if plain && !is_this_computer(host) && !allow_plain_http {
        return Err(say("remote_plain"));
    }
    Ok(())
}

/// A speech server on this computer or in Tailscale's range, or nothing.
pub fn speech_server(url: &str) -> Result<String, Refused> {
    let given = url.strip_suffix('/').unwrap_or(url);
    let fits = url.is_empty()
        || Parts::of(url).is_ok_and(|parts| {
            let address = address_of(&parts.host);
            let port = parts.port.clone().ok().flatten().filter(|&port| port != 0);
            address.is_some_and(|address| is_loopback(address) || is_tailscale(address))
                && port.is_some_and(|port| given == format!("http://{}:{port}", parts.authority()))
        });
    if fits {
        Ok(given.to_owned())
    } else {
        Err(say("speech_server"))
    }
}

/// The longest address of a repository.
pub const LONGEST: usize = 300;

/// `owner/repo` on GitHub, or a plain `https://` address of a public host.
pub fn marketplace(source: &str) -> Result<(), Refused> {
    if has_control(source) {
        return Err(say("no_control"));
    }
    if is_github_repository(source) {
        return Ok(());
    }
    let parts = Parts::of(source)?;
    let is_https = source.chars().count() <= LONGEST && parts.scheme == "https";
    let plain = is_https
        && parts.port.clone()?.is_none()
        && !(parts.has_login() || parts.has_query || parts.has_fragment);
    if !plain {
        return Err(say("marketplace"));
    }
    let above = parts.path.split('/').any(|part| part == "..");
    if !is_plain_path(parts.path) || above || parts.path == "/" {
        return Err(say("marketplace_path"));
    }
    let host = parts.host.as_str();
    if address_of(host).is_some() {
        return Err(say("marketplace_address"));
    }
    let labels: Vec<_> = host.split('.').collect();
    let last = labels.last().copied().unwrap_or_default();
    if labels.len() < 2 || !labels.iter().all(|label| is_label(label)) || is_number(last) {
        return Err(say("marketplace_host"));
    }
    let mut private = DEFINITION.private_suffixes.iter();
    if private.any(|suffix| host.ends_with(suffix)) {
        return Err(say("marketplace_private"));
    }
    Ok(())
}

/// Where Git finds what [`marketplace`] takes: the host in lower case, and the path from it.
pub fn repository(source: &str) -> Result<(String, String), Refused> {
    marketplace(source)?;
    if is_github_repository(source) {
        let name = source.strip_suffix(".git").unwrap_or(source);
        return Ok(("github.com".into(), format!("/{name}.git")));
    }
    let parts = Parts::of(source.strip_suffix('/').unwrap_or(source))?;
    Ok((parts.host, parts.path.to_owned()))
}

/// The address Git clones of what [`marketplace`] takes.
pub fn cloned(source: &str) -> Result<String, Refused> {
    marketplace(source)?;
    if is_github_repository(source) {
        let name = source.strip_suffix(".git").unwrap_or(source);
        return Ok(format!("https://github.com/{name}.git"));
    }
    Ok(source.strip_suffix('/').unwrap_or(source).to_owned())
}

/// Whether a resolver takes the end of a host name for a part of an address: `127.1`, `0x7f.1`.
fn is_number(label: &str) -> bool {
    match label.strip_prefix("0x") {
        Some(digits) => digits
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f')),
        None => label.bytes().all(|byte| byte.is_ascii_digit()),
    }
}

/// `owner/repo`, as GitHub names them.
pub fn is_github_repository(source: &str) -> bool {
    let named = |name: &str| {
        (1..=100).contains(&name.len())
            && name
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || b"._-".contains(&byte))
    };
    source.split_once('/').is_some_and(|(owner, repository)| {
        named(owner)
            && named(repository)
            && owner.starts_with(|first: char| first.is_ascii_alphanumeric())
    })
}
