//! One request to Spotify, and what became of it.

use bytes::Bytes;
use http::{HeaderMap, HeaderValue, Method, header};
use jarvis_system::until::Until;
use jarvis_tools_web::{
    address::Target,
    body::{self, Fault},
    client::{Ask, Client, Manner, Reach, Trouble},
};

use crate::facts::{FACTS, seconds};

/// More than any answer of Spotify's holds.
const LARGEST: usize = 16 * 1024 * 1024;

pub struct Said {
    pub status: u16,
    pub headers: HeaderMap,
    pub body: Vec<u8>,
}

/// Why there is no answer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Lost {
    /// Nothing was sent.
    Unreachable,
    /// It may have arrived, and nothing came back in time.
    Slow,
    /// It may have arrived, and the answer broke off or cannot be read.
    Broken,
}

pub struct Letter<'a> {
    pub method: Method,
    pub url: &'a str,
    /// Its type and text, when there is one.
    pub body: Option<(&'static str, String)>,
    pub token: Option<&'a str>,
    /// It is not sent after this. `None` is for what changes nothing at Spotify.
    pub until: Option<Until>,
}

/// Sends `letter` once. Each silence may last `silence` seconds.
pub async fn send(
    client: &Client,
    letter: Letter<'_>,
    silence: f64,
    http2: bool,
) -> Result<Said, Lost> {
    let target = Target::of_service(letter.url).ok_or(Lost::Unreachable)?;
    let mut headers = HeaderMap::new();
    headers.insert(header::ACCEPT, HeaderValue::from_static("*/*"));
    if let Some(token) = letter.token {
        let mut bearer =
            HeaderValue::from_str(&format!("Bearer {token}")).map_err(|_| Lost::Unreachable)?;
        bearer.set_sensitive(true);
        headers.insert(header::AUTHORIZATION, bearer);
    }
    let body = letter.body.map_or(Bytes::new(), |(kind, text)| {
        headers.insert(header::CONTENT_TYPE, HeaderValue::from_static(kind));
        text.into()
    });
    if body.is_empty() && matches!(letter.method, Method::POST | Method::PUT) {
        // Spotify refuses a command that does not say how long it is.
        headers.insert(header::CONTENT_LENGTH, HeaderValue::from_static("0"));
    }
    let ask = Ask {
        method: letter.method,
        target: &target,
        headers: &headers,
        body,
        until: letter.until,
    };
    let manner = Manner {
        reach: Reach::Service,
        connect: seconds(FACTS.limits.connect_s),
        silence: seconds(silence),
    };
    let mut answer = client.ask(&ask, manner, http2).await.map_err(|failed| {
        if failed.sent {
            lost(&failed.trouble)
        } else {
            Lost::Unreachable
        }
    })?;
    let read = body::read(&mut answer, LARGEST + 1).await;
    let body = read.map_err(|fault| match fault {
        Fault::Trouble(trouble) => lost(&trouble),
        Fault::UnknownCompression | Fault::BrokenCompression => Lost::Broken,
    })?;
    if body.len() > LARGEST {
        return Err(Lost::Broken);
    }
    Ok(Said {
        status: answer.status.as_u16(),
        headers: answer.headers.clone(),
        body,
    })
}

fn lost(trouble: &Trouble) -> Lost {
    match trouble {
        Trouble::Slow => Lost::Slow,
        _ => Lost::Broken,
    }
}
