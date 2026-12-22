//! One answer from a fixed service, as JSON.

use http::{HeaderMap, HeaderValue, StatusCode, header};
use serde::de::DeserializeOwned;
use serde_json::Value;
use tokio::time::timeout;

use crate::{
    address::Target,
    body,
    client::{Client, Manner, Trouble},
    facts::{FACTS, seconds},
    text,
};

pub enum Problem {
    /// No answer, or not in time.
    /// Or an answer that breaks off or cannot be inflated.
    Down,
    TooLarge,
}

pub struct Said {
    pub status: StatusCode,
    pub headers: HeaderMap,
    /// Empty unless the status is OK.
    pub body: Vec<u8>,
}

/// Asks a service at `address` with `query`, and reads at most `limit` bytes of its answer.
pub async fn ask(
    client: &Client,
    address: &str,
    query: &[(&str, String)],
    manner: Manner,
    limit: usize,
) -> Result<Said, Problem> {
    let down = |_: Trouble| Problem::Down;
    let whole = format!("{address}?{}", text::query(query));
    let target = Target::of_service(&whole).ok_or(Problem::Down)?;
    let mut headers = HeaderMap::new();
    headers.insert(header::ACCEPT, HeaderValue::from_static("*/*"));
    let mut answer = client.get(&target, &headers, manner).await.map_err(down)?;
    let mut said = Said {
        status: answer.status,
        headers: answer.headers.clone(),
        body: Vec::new(),
    };
    if said.status == StatusCode::OK {
        let read = body::read(&mut answer, limit + 1);
        said.body = timeout(seconds(FACTS.limits.answer_s), read)
            .await
            .map_err(|_| Problem::Down)?
            .map_err(|_| Problem::Down)?;
        if said.body.len() > limit {
            return Err(Problem::TooLarge);
        }
    }
    Ok(said)
}

/// Reads JSON. An escape of half a character, which a cut text leaves behind, becomes U+FFFD
/// instead of making the whole answer unreadable.
pub fn json<T: DeserializeOwned>(body: &[u8]) -> Option<T> {
    let body = body.strip_prefix(b"\xef\xbb\xbf").unwrap_or(body);
    serde_json::from_slice(body)
        .ok()
        .or_else(|| serde_json::from_slice(&whole_characters(body)?).ok())
}

fn whole_characters(body: &[u8]) -> Option<Vec<u8>> {
    let mut fixed = body.to_vec();
    let unit = |at: usize| {
        let escape = body.get(at..at + 6)?;
        let digits = std::str::from_utf8(escape.strip_prefix(b"\\u")?).ok()?;
        u16::from_str_radix(digits, 16).ok()
    };
    let (mut at, mut changed) = (0, false);
    while at < body.len() {
        if body[at] != b'\\' {
            at += 1;
            continue;
        }
        at += match (unit(at), unit(at + 6)) {
            (Some(0xd800..=0xdbff), Some(0xdc00..=0xdfff)) => 12,
            (Some(0xd800..=0xdfff), _) => {
                fixed[at..at + 6].copy_from_slice(b"\\ufffd");
                changed = true;
                6
            }
            _ => 2,
        };
    }
    changed.then_some(fixed)
}

/// `str(value or "")` for what stands where a text belongs. A list or an object there is no text.
pub fn words(value: Option<&Value>) -> String {
    match value {
        Some(Value::String(text)) => text.clone(),
        Some(Value::Bool(true)) => "True".into(),
        Some(Value::Number(number)) => match number.as_f64() {
            Some(0.0) | None => String::new(),
            Some(value) if number.is_f64() => text::number(value),
            Some(_) => number.to_string(),
        },
        _ => String::new(),
    }
}
