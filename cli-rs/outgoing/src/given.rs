//! The addresses a conversation gave: in the user's words, a search, a page, a file or a command.
use std::collections::HashMap;

use jarvis_contracts::words::hex;
use sha2::{Digest as _, Sha256};

use crate::{
    FACTS,
    address::written,
    text::{is_printable, is_space},
    url::split,
};

const LIMITS: jarvis_contracts::Json = FACTS.at("given");
/// The addresses that are remembered, the newest.
const KEPT: usize = LIMITS.at("kept").whole();
/// The characters of the longest one.
pub(crate) const LONGEST: usize = LIMITS.at("characters").whole();
/// The characters of a text whose addresses are.
const READ: usize = LIMITS.at("text").whole();
/// The characters of a digest.
const DIGEST: usize = 32;

/// Each as a digest. Two spellings of one address are one, its fragment included.
#[derive(Clone, Debug, Default)]
pub struct Given {
    seen: HashMap<String, usize>,
    next: usize,
}

impl Given {
    /// What `newest` returned. Anything else in the list is left out.
    pub fn restored<'a>(digests: impl IntoIterator<Item = &'a str>) -> Self {
        let mut given = Self::default();
        let is_digest = |text: &&str| {
            text.len() == DIGEST && text.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        };
        for digest in digests.into_iter().filter(is_digest) {
            given.put(digest.to_owned());
        }
        given.trim();
        given
    }

    /// Remember an address, as it was given.
    pub fn add(&mut self, address: &str) {
        if let Some(digest) = digest(address) {
            self.put(digest);
        }
        self.trim();
    }

    /// Remember the addresses written in a text.
    pub fn read(&mut self, text: &str) {
        let end = text
            .char_indices()
            .nth(READ)
            .map_or(text.len(), |(at, _)| at);
        for way in written(&text[..end]).into_iter().flatten() {
            if way.chars().count() <= LONGEST
                && let Some(digest) = digest(&way)
            {
                self.put(digest);
            }
        }
        self.trim();
    }

    /// Whether this very address was given.
    pub fn has(&self, address: &str) -> bool {
        digest(address).is_some_and(|digest| self.seen.contains_key(&digest))
    }

    /// Every digest, the newest last, to keep with a chat.
    pub fn newest(&self) -> Vec<&str> {
        let mut all: Vec<_> = self.seen.iter().collect();
        all.sort_unstable_by_key(|(_, at)| **at);
        all.into_iter().map(|(digest, _)| digest.as_str()).collect()
    }

    fn put(&mut self, digest: String) {
        self.next += 1;
        self.seen.insert(digest, self.next);
    }

    fn trim(&mut self) {
        if self.seen.len() > KEPT {
            let mut places: Vec<_> = self.seen.values().copied().collect();
            places.sort_unstable();
            let oldest = places[places.len() - KEPT];
            self.seen.retain(|_, at| *at >= oldest);
        }
    }
}

fn digest(address: &str) -> Option<String> {
    let one_word = address.chars().all(|c| is_printable(c) && !is_space(c));
    one_word.then(|| {
        let mut digest = hex(&Sha256::digest(canonical(address, true)));
        digest.truncate(DIGEST);
        digest
    })
}

/// A given address in its one spelling, so that how it was written tells nothing.
///
/// A slash at the end of the path stays: it may be another page.
pub fn spelled(address: &str) -> String {
    let one = canonical(address, true);
    let ended = |text: &str| split(text).is_some_and(|parts| parts.path.ends_with('/'));
    if !ended(address) || ended(&one) {
        return one;
    }
    let at = one.find(['?', '#']).unwrap_or(one.len());
    format!("{}/{}", &one[..at], &one[at..])
}

/// `address` with the spellings that name one resource written one way. Its fragment is kept only
/// `with_fragment`: it is not sent, but the page's scripts read it.
///
/// Only what cannot change which page is asked for or carry anything to it: the scheme and host in
/// lower case, a default port and a slash at the end of a path left out, and percent-escapes in
/// capitals with those of plain characters undone. One with a user name only equals itself.
pub fn canonical(address: &str, with_fragment: bool) -> String {
    let Some(parts) = split(address) else {
        return address.to_owned();
    };
    let (host, _) = parts.host_and_port();
    let Ok(port) = parts.port() else {
        return address.to_owned();
    };
    if host.is_empty() || parts.has_user() {
        return address.to_owned();
    }
    let scheme = parts.scheme.as_deref().unwrap_or_default();
    let host = if host.contains(':') {
        format!("[{host}]")
    } else {
        host
    };
    let port = match (scheme, port) {
        (_, None) | ("http", Some(80)) | ("https", Some(443)) => String::new(),
        (_, Some(port)) => format!(":{port}"),
    };
    let path = unescaped(&parts.path);
    let path = Some(path.trim_end_matches('/')).filter(|path| !path.is_empty());
    let mut whole = format!("{scheme}://{host}{port}{}", path.unwrap_or("/"));
    let fragment = parts.fragment.filter(|_| with_fragment);
    for (mark, part) in [('?', &parts.query), ('#', &fragment)] {
        if let Some(part) = part.as_deref().filter(|part| !part.is_empty()) {
            whole.push(mark);
            whole.push_str(&unescaped(part));
        }
    }
    whole
}

fn unescaped(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(at) = rest.find('%') {
        out.push_str(&rest[..at]);
        let escape = rest.get(at + 1..at + 3);
        let escape = escape.filter(|hex| hex.bytes().all(|b| b.is_ascii_hexdigit()));
        let Some(hex) = escape else {
            out.push('%');
            rest = &rest[at + 1..];
            continue;
        };
        match u8::from_str_radix(hex, 16) {
            Ok(b) if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') => {
                out.push(b.into());
            }
            _ => {
                out.push('%');
                out.push_str(&hex.to_ascii_uppercase());
            }
        }
        rest = &rest[at + 3..];
    }
    out + rest
}
