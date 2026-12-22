//! Persistent authenticated WebSocket for model steps (ADR 0064).
//!
//! Negotiates optional `cancel` (in-band cancellation without dropping the socket)
//! and `zlib` (bounded binary compression for large requests) capabilities while
//! staying fully compatible with plain v1 WebSocket gateways and falling back to
//! HTTP/SSE on older gateways that do not serve `/gateway/v1/chat/ws`.

use std::{
    io::Write,
    sync::{
        Mutex,
        atomic::{AtomicBool, Ordering},
    },
    time::Duration,
};

use flate2::{Compression, write::ZlibEncoder};
use futures_util::{FutureExt, SinkExt, StreamExt};
use reqwest::header::{HeaderMap, HeaderName, HeaderValue};
use serde_json::{Value, json};
use socket2::{SockRef, TcpKeepalive};
use tokio::net::TcpStream;
use tokio_tungstenite::{
    MaybeTlsStream, WebSocketStream, connect_async_with_config,
    tungstenite::{
        Error as WsError, Message, client::IntoClientRequest, http::HeaderValue as WsHeaderValue,
        protocol::WebSocketConfig,
    },
};

use jarvis_contracts::LIMITS;

use crate::{
    auth::Session,
    chat::{Draft, whole_value},
    http::{self, Budget, Failure, Result},
};

const ROUTE: &str = "/gateway/v1/chat/ws";
const CAPS_HEADER: &str = "X-Jarvis-Capabilities";
const CAPS_VALUE: &str = "cancel,zlib";
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(4);
const MAX_AGE: Duration = Duration::from_secs(29 * 60);
const PROBE_AFTER: Duration = Duration::from_secs(15);
const PROBE_TIMEOUT: Duration = Duration::from_secs(1);
const CANCEL_DRAIN: Duration = Duration::from_millis(400);
const ZLIB_THRESHOLD: usize = 1024;
const MAX_FRAME: usize = 16 * 1024 * 1024;
const MAX_CALL: usize = LIMITS.at("model_call").at("bytes").whole();
const MAX_ID: u32 = LIMITS.at("model_call").at("last_id").whole() as u32;
static NEVER: AtomicBool = AtomicBool::new(false);

struct ChatLink {
    stream: WebSocketStream<MaybeTlsStream<TcpStream>>,
    access: String,
    last: Duration,
    opened: Duration,
    key: u32,
    caps_cancel: bool,
    caps_zlib: bool,
}

#[derive(Default)]
pub(crate) struct ChatPool {
    idle: Mutex<Option<ChatLink>>,
    unsupported: AtomicBool,
}

pub(crate) struct WsReply {
    pub body: Value,
    pub warning: Option<String>,
}

enum WsOutcome {
    Reply(WsReply),
    Unsupported,
}

impl ChatPool {
    /// Pre-warm an authenticated WebSocket so the first model step pays zero handshake RTTs.
    pub fn warm(&self, server: &str, session: &Session, cancel: &AtomicBool) {
        if self.unsupported.load(Ordering::Acquire) {
            return;
        }
        {
            let mut idle = self.idle.lock().unwrap_or_else(|e| e.into_inner());
            if idle
                .as_ref()
                .is_some_and(|link| http::now().saturating_sub(link.opened) < MAX_AGE)
            {
                return;
            }
            *idle = None;
        }
        let budget = Budget::new(cancel, HANDSHAKE_TIMEOUT);
        let _ = session.authenticated(budget, false, |access| {
            match connect(server, access, budget)? {
                Some(link) => {
                    let mut guard = self.idle.lock().unwrap_or_else(|e| e.into_inner());
                    if guard.is_none() {
                        *guard = Some(link);
                    }
                    Ok(())
                }
                None => {
                    self.unsupported.store(true, Ordering::Release);
                    Ok(())
                }
            }
        });
    }

    /// Execute one completion over the persistent WebSocket, or return `Ok(None)` to fall back to HTTP.
    pub fn complete(
        &self,
        server: &str,
        session: &Session,
        body: &Value,
        budget: Budget<'_>,
        callback: &mut dyn FnMut(Value),
    ) -> Result<Option<WsReply>> {
        if self.unsupported.load(Ordering::Acquire) {
            return Ok(None);
        }
        let callback = std::cell::RefCell::new(callback);
        let outcome = session.authenticated(budget, true, |access| {
            let mut link = self.take(access, budget);
            if link.is_none() {
                match connect(server, access, budget)? {
                    Some(fresh) => link = Some(fresh),
                    None => {
                        self.unsupported.store(true, Ordering::Release);
                        return Ok(WsOutcome::Unsupported);
                    }
                }
            }
            let mut link = link.expect("connected link");
            link.key += 1;
            let key = link.key;
            let frame = build_generate_message(key, body, link.caps_zlib)?;
            if frame.raw_len > MAX_CALL {
                self.put(link);
                let mut f = Failure::new("invalid_request", "Model request is too large.");
                f.status = 413;
                return Err(f);
            }
            budget.check()?;
            if budget.wait(link.stream.send(frame.message))?.is_err() {
                return Err(Failure::lost());
            }
            let mut cb = callback.borrow_mut();
            match receive_turn(&mut link, key, budget, *cb) {
                Ok((reply, reusable)) => {
                    if reusable {
                        self.put(link);
                    }
                    Ok(WsOutcome::Reply(reply))
                }
                Err((err, reusable)) => {
                    if reusable {
                        self.put(link);
                    }
                    Err(err)
                }
            }
        })?;
        Ok(match outcome {
            WsOutcome::Reply(reply) => Some(reply),
            WsOutcome::Unsupported => None,
        })
    }

    fn take(&self, access: &str, budget: Budget<'_>) -> Option<ChatLink> {
        let mut link = self.idle.lock().unwrap_or_else(|e| e.into_inner()).take()?;
        if link.access != access
            || link.key >= MAX_ID
            || http::now().saturating_sub(link.opened) >= MAX_AGE
        {
            return None;
        }
        if http::now().saturating_sub(link.last) < PROBE_AFTER {
            // Only reuse a quiet stream. A pending close, EOF or leftover frame
            // invalidates the link before dispatch. Never retry a sent request.
            return budget
                .wait(async { link.stream.next().now_or_never().is_none() })
                .ok()?
                .then_some(link);
        }
        let probe_budget = Budget {
            end: budget.end.min(http::now() + PROBE_TIMEOUT),
            cancel: budget.cancel,
        };
        probe_budget
            .wait(link.stream.send(Message::text(r#"{"type":"ping"}"#)))
            .ok()
            .and_then(std::result::Result::ok)?;
        match read_json(&mut link.stream, probe_budget) {
            Ok(frame) if frame["type"] == "pong" => Some(link),
            _ => None,
        }
    }

    fn put(&self, mut link: ChatLink) {
        if link.key >= MAX_ID {
            return;
        }
        link.last = http::now();
        let mut guard = self.idle.lock().unwrap_or_else(|e| e.into_inner());
        *guard = Some(link);
    }
}

struct BuiltFrame {
    message: Message,
    raw_len: usize,
}

fn build_generate_message(key: u32, body: &Value, allow_zlib: bool) -> Result<BuiltFrame> {
    let payload = json!({"type": "generate", "id": key, "body": body});
    let raw = serde_json::to_vec(&payload).map_err(|_| Failure::invalid())?;
    let raw_len = raw.len();
    if allow_zlib && raw_len >= ZLIB_THRESHOLD {
        let mut encoder = ZlibEncoder::new(Vec::with_capacity(raw_len / 3), Compression::fast());
        if encoder.write_all(&raw).is_ok()
            && let Ok(compressed) = encoder.finish()
            && compressed.len() < raw_len
        {
            return Ok(BuiltFrame {
                message: Message::binary(compressed),
                raw_len,
            });
        }
    }
    let text = String::from_utf8(raw).map_err(|_| Failure::invalid())?;
    Ok(BuiltFrame {
        message: Message::text(text),
        raw_len,
    })
}

/// Notice a network that went away while the model thinks, which may take minutes without a word.
/// As the HTTP client does: three unanswered probes, 15 seconds apart.
fn keep_alive(stream: &WebSocketStream<MaybeTlsStream<TcpStream>>) {
    let tcp = match stream.get_ref() {
        MaybeTlsStream::Plain(tcp) => tcp,
        MaybeTlsStream::Rustls(tls) => tls.get_ref().0,
        _ => return,
    };
    let every = Duration::from_secs(15);
    let probes = TcpKeepalive::new()
        .with_time(every)
        .with_interval(every)
        .with_retries(3);
    let _ = SockRef::from(tcp).set_tcp_keepalive(&probes);
}

fn connect(server: &str, access: &str, budget: Budget<'_>) -> Result<Option<ChatLink>> {
    let url = format!(
        "ws{}{ROUTE}",
        server
            .strip_prefix("http")
            .ok_or_else(|| Failure::new("invalid_request", "Invalid gateway address."))?
    );
    let mut request = url
        .as_str()
        .into_client_request()
        .map_err(|_| Failure::invalid())?;
    let mut auth =
        WsHeaderValue::from_str(&format!("Bearer {access}")).map_err(|_| Failure::invalid())?;
    auth.set_sensitive(true);
    request.headers_mut().insert("Authorization", auth);
    request
        .headers_mut()
        .insert(CAPS_HEADER, WsHeaderValue::from_static(CAPS_VALUE));
    let config = WebSocketConfig::default()
        .max_message_size(Some(MAX_FRAME))
        .max_frame_size(Some(MAX_FRAME));
    let handshake_budget = Budget {
        end: budget.end.min(http::now() + HANDSHAKE_TIMEOUT),
        cancel: budget.cancel,
    };
    let (mut stream, _) = match handshake_budget
        .wait(connect_async_with_config(request, Some(config), true))
        .map_err(|err| {
            if err.code == "timeout" && http::now() < budget.end {
                return Failure::unreachable();
            }
            err
        })? {
        Ok(pair) => pair,
        Err(WsError::Http(response)) => {
            let status = response.status().as_u16();
            if matches!(status, 200 | 404 | 405 | 426 | 501) {
                return Ok(None);
            }
            let body = response
                .body()
                .as_deref()
                .and_then(|b| serde_json::from_slice::<Value>(b).ok())
                .unwrap_or(Value::Null);
            let mut headers = HeaderMap::new();
            for (k, v) in response.headers() {
                if let (Ok(name), Ok(val)) = (
                    HeaderName::from_bytes(k.as_str().as_bytes()),
                    HeaderValue::from_bytes(v.as_bytes()),
                ) {
                    headers.insert(name, val);
                }
            }
            // Some legacy/mock HTTP fixtures answer unknown routes with 400 or 200.
            if status == 400
                && body["error"]["type"].as_str() != Some("invalid_request")
                && body["error"]["code"].as_str().is_none()
            {
                return Ok(None);
            }
            let mut failure = Failure::refusal(status, &headers, &body);
            failure.dispatched = false;
            return Err(failure);
        }
        Err(WsError::Protocol(_) | WsError::HttpFormat(_)) => {
            // An HTTP/1.0 server or non-WebSocket proxy cannot complete RFC 6455 upgrade;
            // fall back cleanly to HTTP/SSE.
            return Ok(None);
        }
        Err(_) => return Err(Failure::unreachable()),
    };
    keep_alive(&stream);
    let ready = read_json(&mut stream, handshake_budget).map_err(|err| {
        if err.code == "cancelled" || http::now() >= budget.end {
            return err;
        }
        Failure::unreachable()
    })?;
    if ready["type"] != "ready" || ready["version"] != 1 {
        return Ok(None);
    }
    let caps = ready["capabilities"].as_array();
    let has_cap =
        |name: &str| caps.is_some_and(|list| list.iter().any(|item| item.as_str() == Some(name)));
    Ok(Some(ChatLink {
        stream,
        access: access.to_owned(),
        last: http::now(),
        opened: http::now(),
        key: 0,
        caps_cancel: has_cap("cancel"),
        caps_zlib: has_cap("zlib"),
    }))
}

fn read_json(
    stream: &mut WebSocketStream<MaybeTlsStream<TcpStream>>,
    budget: Budget<'_>,
) -> Result<Value> {
    loop {
        let next = budget.wait(stream.next())?;
        match next {
            Some(Ok(Message::Text(text))) => return http::parse_object(text.as_bytes()),
            Some(Ok(Message::Ping(_) | Message::Pong(_))) => continue,
            _ => return Err(Failure::lost()),
        }
    }
}

fn extract_headers(frame: &Value) -> HeaderMap {
    let mut map = HeaderMap::new();
    if let Some(obj) = frame["headers"].as_object() {
        for (k, v) in obj {
            if let Some(s) = v.as_str()
                && let (Ok(name), Ok(val)) = (
                    HeaderName::from_bytes(k.as_bytes()),
                    HeaderValue::from_str(s),
                )
            {
                map.insert(name, val);
            }
        }
    }
    map
}

fn usage_warning(headers: &HeaderMap) -> Option<String> {
    headers
        .get("X-Jarvis-Usage-Warning")
        .and_then(|h| h.to_str().ok())
        .map(http::clean_line)
        .filter(|w| !w.is_empty())
}

fn drain_cancel(link: &mut ChatLink, key: u32) -> bool {
    if !link.caps_cancel {
        return false;
    }
    let drain = Budget::new(&NEVER, CANCEL_DRAIN);
    let cancel_msg = json!({"type": "cancel", "id": key}).to_string();
    if drain
        .wait(link.stream.send(Message::text(cancel_msg)))
        .ok()
        .and_then(std::result::Result::ok)
        .is_none()
    {
        return false;
    }
    while let Ok(frame) = read_json(&mut link.stream, drain) {
        if frame["id"].as_u64() != Some(u64::from(key)) {
            return false;
        }
        match frame["type"].as_str() {
            Some("interrupted" | "done" | "result") => return true,
            Some("start" | "delta") => continue,
            _ => return false,
        }
    }
    false
}

fn receive_turn(
    link: &mut ChatLink,
    key: u32,
    budget: Budget<'_>,
    callback: &mut dyn FnMut(Value),
) -> std::result::Result<(WsReply, bool), (Failure, bool)> {
    let first = match read_json(&mut link.stream, budget) {
        Ok(frame) => frame,
        Err(err) if err.code == "cancelled" => {
            let reusable = drain_cancel(link, key);
            return Err((err.sent(), reusable));
        }
        Err(err) => return Err((err.sent(), false)),
    };
    if first["id"].as_u64() != Some(u64::from(key)) {
        return Err((Failure::invalid(), false));
    }
    let headers = extract_headers(&first);
    let warning = usage_warning(&headers);
    match first["type"].as_str() {
        Some("result") => {
            let status = first["status"].as_u64().unwrap_or(0) as u16;
            if (200..300).contains(&status) {
                match whole_value(first["body"].clone()) {
                    Ok(body) => Ok((WsReply { body, warning }, true)),
                    Err(err) => Err((err, true)),
                }
            } else {
                Err((Failure::refusal(status, &headers, &first["body"]), true))
            }
        }
        Some("start") => {
            let status = first["status"].as_u64().unwrap_or(0) as u16;
            if !(200..300).contains(&status) {
                return Err((Failure::invalid(), false));
            }
            let mut draft = Draft::default();
            loop {
                let frame = match read_json(&mut link.stream, budget) {
                    Ok(frame) => frame,
                    Err(err) if err.code == "cancelled" => {
                        let reusable = drain_cancel(link, key);
                        return Err((err.sent(), reusable));
                    }
                    Err(err) => return Err((err.sent(), false)),
                };
                if frame["id"].as_u64() != Some(u64::from(key)) {
                    return Err((Failure::invalid(), false));
                }
                match frame["type"].as_str() {
                    Some("delta") => {
                        if let Err(err) = draft.feed(frame["event"].clone(), callback) {
                            let reusable = drain_cancel(link, key);
                            return Err((err.sent(), reusable));
                        }
                    }
                    Some("done") => match draft.complete() {
                        Ok(body) => return Ok((WsReply { body, warning }, true)),
                        Err(err) => return Err((err.sent(), true)),
                    },
                    Some("interrupted") => {
                        return Err((
                            Failure::new(
                                "stream",
                                "Gateway closed the stream before the answer finished.",
                            )
                            .sent(),
                            true,
                        ));
                    }
                    _ => return Err((Failure::invalid(), false)),
                }
            }
        }
        _ => Err((Failure::invalid(), false)),
    }
}
