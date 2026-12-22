//! Optional transport for push-to-talk and wake listening. No audio devices are opened.
use std::{sync::atomic::AtomicBool, time::Duration};

use futures_util::{SinkExt, StreamExt};
use serde_json::Value;
use tokio::net::TcpStream;
use tokio_tungstenite::{
    MaybeTlsStream, WebSocketStream, connect_async_with_config,
    tungstenite::{
        Error, Message, client::IntoClientRequest, http::HeaderValue, protocol::WebSocketConfig,
    },
};

use crate::{
    Gateway,
    http::{self, Budget, Failure},
};

/// Who follows up on an answer is speaking already when this connection is made. What they say waits
/// in a buffer of 8.2 s meanwhile, so neither the connection nor a send may take long.
const FOLLOW_UP: &str = "/gateway/v1/listen?request=1";
const FOLLOW_UP_WAIT: Duration = Duration::from_secs(3);

/// One authenticated voice connection. Drop it to stop the stream.
pub struct VoiceSocket {
    stream: WebSocketStream<MaybeTlsStream<TcpStream>>,
    /// The most that one send may take.
    patience: Duration,
}

impl Gateway {
    /// Open either `/gateway/v1/listen` or `/gateway/v1/wake-listen`.
    pub fn voice_socket(&self, route: &str, cancel: &AtomicBool) -> Result<VoiceSocket, String> {
        if !matches!(
            route,
            "/gateway/v1/listen" | FOLLOW_UP | "/gateway/v1/wake-listen"
        ) {
            return Err("Invalid voice endpoint.".into());
        }
        let url = format!(
            "ws{}{route}",
            self.server()
                .strip_prefix("http")
                .ok_or("Invalid gateway address.")?
        );
        let (within, patience) = if route == FOLLOW_UP {
            (FOLLOW_UP_WAIT, FOLLOW_UP_WAIT)
        } else {
            (Duration::from_secs(15), Duration::from_secs(10))
        };
        let budget = Budget::new(cancel, within);
        self.session
            .authenticated(budget, false, |access| {
                let mut request = url
                    .as_str()
                    .into_client_request()
                    .map_err(|_| Failure::invalid())?;
                let mut header = HeaderValue::from_str(&format!("Bearer {access}"))
                    .map_err(|_| Failure::invalid())?;
                header.set_sensitive(true);
                request.headers_mut().insert("Authorization", header);
                let config = WebSocketConfig::default()
                    .max_message_size(Some(1024 * 1024))
                    .max_frame_size(Some(1024 * 1024));
                let (stream, _) = budget
                    .wait(connect_async_with_config(request, Some(config), true))?
                    .map_err(|err| {
                        let mut failure =
                            Failure::new("network", "Could not connect to the voice gateway.");
                        if let Error::Http(response) = err {
                            failure.status = response.status().as_u16();
                            failure.message = format!(
                                "Voice gateway rejected the connection (HTTP {}).",
                                failure.status
                            );
                        }
                        failure
                    })?;
                Ok(VoiceSocket { stream, patience })
            })
            .map_err(String::from)
    }
}

impl VoiceSocket {
    fn send(&mut self, message: Message, cancel: &AtomicBool) -> Result<(), String> {
        Budget::new(cancel, self.patience)
            .wait(self.stream.send(message))?
            .map_err(|_| "Voice connection closed.".into())
    }

    pub fn send_bytes(&mut self, bytes: &[u8], cancel: &AtomicBool) -> Result<(), String> {
        self.send(Message::binary(bytes.to_vec()), cancel)
    }

    pub fn send_json(&mut self, body: &Value, cancel: &AtomicBool) -> Result<(), String> {
        self.send(Message::text(body.to_string()), cancel)
    }

    /// Wait for one event. A quiet interval returns None and leaves the connection open.
    pub fn receive(
        &mut self,
        timeout: Duration,
        cancel: &AtomicBool,
    ) -> Result<Option<Value>, String> {
        let budget = Budget::new(cancel, timeout);
        loop {
            let event = match budget.wait(self.stream.next()) {
                Ok(event) => event,
                Err(e) if e.code == "timeout" => return Ok(None),
                Err(e) => return Err(e.into()),
            };
            match event {
                Some(Ok(Message::Text(text))) => {
                    return Ok(Some(http::parse_object(text.as_bytes())?));
                }
                Some(Ok(Message::Ping(_) | Message::Pong(_))) => continue,
                _ => return Err("Voice connection closed.".into()),
            }
        }
    }
}
