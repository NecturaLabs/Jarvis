//! OpenAI-compatible completions. A streamed draft is final only after [DONE].
use std::{collections::BTreeMap, sync::atomic::AtomicBool, time::Duration};

use reqwest::Response;
use serde_json::{Value, json};

use crate::{
    Gateway,
    http::{self, Budget, Failure, MAX_RESPONSE, Result},
};

const ROUTE: &str = "/gateway/v1/chat/completions";

#[derive(Default)]
struct Call {
    id: String,
    name: String,
    arguments: String,
}

#[derive(Default)]
pub(crate) struct Draft {
    content: String,
    thinking: String,
    calls: BTreeMap<u64, Call>,
    finish: Option<String>,
    metadata: Value,
}

fn append(target: &mut String, part: &Value) -> Result<()> {
    if !part.is_null() {
        target.push_str(part.as_str().ok_or_else(Failure::invalid)?);
    }
    Ok(())
}

impl Draft {
    pub(crate) fn feed(&mut self, event: Value, callback: &mut dyn FnMut(Value)) -> Result<()> {
        if event.get("error").is_some() {
            return Err(Failure::new("stream", "Gateway reported a failed stream."));
        }
        for key in [
            "id",
            "model",
            "created",
            "usage",
            "timings",
            "system_fingerprint",
        ] {
            if !event[key].is_null() {
                self.metadata[key] = event[key].clone();
            }
        }
        if event.get("choices").is_none()
            && (event["usage"].is_object() || event["timings"].is_object())
        {
            return Ok(());
        }
        let choices = event["choices"].as_array().ok_or_else(Failure::invalid)?;
        let Some(choice) = choices.first() else {
            return Ok(());
        };
        if choices.len() != 1 || !choice.is_object() || choice.get("index").is_some_and(|v| v != 0)
        {
            return Err(Failure::invalid());
        }
        if let Some(reason) = choice["finish_reason"].as_str() {
            self.finish = Some(reason.into());
        }
        let delta = &choice["delta"];
        if delta.is_null() && self.finish.is_some() {
            return Ok(());
        }
        if !delta.is_object() {
            return Err(Failure::invalid());
        }
        append(&mut self.content, &delta["content"])?;
        append(&mut self.thinking, &delta["reasoning_content"])?;
        if !delta["tool_calls"].is_null() {
            for part in delta["tool_calls"]
                .as_array()
                .ok_or_else(Failure::invalid)?
            {
                if !part.is_object() || part.get("type").is_some_and(|v| v != "function") {
                    return Err(Failure::invalid());
                }
                let index = match part.get("index") {
                    Some(v) => v.as_u64().ok_or_else(Failure::invalid)?,
                    None => 0,
                };
                let call = self.calls.entry(index).or_default();
                if let Some(id) = part["id"].as_str().filter(|s| !s.is_empty()) {
                    if !call.id.is_empty() && call.id != id {
                        return Err(Failure::invalid());
                    }
                    call.id = id.to_owned();
                }
                append(&mut call.name, &part["function"]["name"])?;
                append(&mut call.arguments, &part["function"]["arguments"])?;
            }
        }
        callback(delta.clone());
        Ok(())
    }

    pub(crate) fn complete(self) -> Result<Value> {
        if !matches!(
            self.finish.as_deref(),
            Some("stop" | "tool_calls" | "length")
        ) || (self.finish.as_deref() == Some("tool_calls") && self.calls.is_empty())
        {
            return Err(Failure::new("stream", "Incomplete gateway reply."));
        }
        let mut message = json!({"role":"assistant","content":self.content});
        if !self.thinking.is_empty() {
            message["reasoning_content"] = Value::String(self.thinking)
        }
        if !self.calls.is_empty() {
            let mut calls = Vec::new();
            for call in self.calls.into_values() {
                if call.name.is_empty() {
                    return Err(Failure::invalid());
                }
                calls.push(json!({"id":call.id,"type":"function","function":{"name":call.name,"arguments":call.arguments}}));
            }
            message["tool_calls"] = Value::Array(calls);
        }
        let mut result = self.metadata;
        result["object"] = json!("chat.completion");
        result["choices"] = json!([{"index":0,"message":message,"finish_reason":self.finish}]);
        Ok(result)
    }
}

pub(crate) fn whole_value(response: Value) -> Result<Value> {
    if !response.is_object()
        || response.get("error").is_some()
        || !response["choices"][0]["message"].is_object()
    {
        return Err(Failure::invalid());
    }
    Ok(response)
}

fn whole(bytes: &[u8]) -> Result<Value> {
    whole_value(http::parse_object(bytes)?)
}

fn receive(
    mut response: Response,
    budget: Budget<'_>,
    callback: &mut dyn FnMut(Value),
) -> Result<Value> {
    let mut draft = Draft::default();
    let mut pending = Vec::new();
    let mut total = 0;
    let mut is_json = None;
    loop {
        let chunk = budget
            .wait(response.chunk())?
            .map_err(|_| Failure::lost())?;
        let eof = chunk.is_none();
        let bytes = chunk.as_deref().unwrap_or_default();
        if total + bytes.len() > MAX_RESPONSE {
            return Err(Failure::new(
                "too_large",
                "Gateway response exceeded the size limit.",
            ));
        }
        if is_json.is_none() {
            is_json = bytes
                .iter()
                .find(|b| !b.is_ascii_whitespace())
                .map(|b| *b == b'{');
        }
        total += bytes.len();
        if is_json == Some(true) {
            pending.extend_from_slice(bytes);
            if eof {
                return whole(&pending);
            }
            continue;
        }
        // Keep only the unfinished line. UTF-8 and JSON may split anywhere in the wire data.
        for line in bytes
            .split_inclusive(|b| *b == b'\n')
            .chain(eof.then_some(&b"\n"[..]))
        {
            pending.extend_from_slice(line);
            if !line.ends_with(b"\n") {
                continue;
            }
            budget.check()?;
            if let Some(data) = pending.strip_prefix(b"data:") {
                let data = data.trim_ascii();
                if data == b"[DONE]" {
                    return draft.complete();
                }
                draft.feed(http::parse_object(data)?, callback)?;
            }
            pending.clear();
        }
        if eof {
            return Err(Failure::new(
                "stream",
                "Gateway closed the stream before the answer finished.",
            ));
        }
    }
}

/// Keep the status for protocol consumers without adding response bodies to errors.
#[derive(Debug)]
pub struct ChatError {
    pub status: u16,
    pub code: String,
    message: String,
}
impl ChatError {
    /// Why the same model step can be asked again, in words for the user. A step changes nothing
    /// until its whole answer is here, so asking twice is safe.
    pub fn passing(&self) -> Option<&'static str> {
        match (self.code.as_str(), self.status) {
            ("network", _) if self.message == http::UNREACHABLE => Some("Cannot connect to Jarvis"),
            ("network" | "stream", _) => Some("Connection dropped"),
            ("busy", _) => Some("Jarvis is busy"),
            // A proxy answers with a bare status while the gateway restarts. A code comes from
            // the gateway itself, which has decided.
            ("", 502..=504 | 520..=530) => Some("Server unavailable"),
            _ => None,
        }
    }
}
impl std::fmt::Display for ChatError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}
impl std::error::Error for ChatError {}
impl From<Failure> for ChatError {
    fn from(f: Failure) -> Self {
        Self {
            status: f.status,
            code: f.code,
            message: f.message,
        }
    }
}
impl Gateway {
    /// Request one completion. Streaming is on by default. Deltas are provisional
    /// until this method returns a complete response.
    pub fn chat(
        &self,
        body: Value,
        cancel: &AtomicBool,
        delta: &mut dyn FnMut(Value),
    ) -> std::result::Result<Value, String> {
        self.chat_with_timeout(body, cancel, delta, Duration::from_secs(600))
    }

    /// Include all connection attempts and reads in the caller's remaining time.
    pub fn chat_with_timeout(
        &self,
        body: Value,
        cancel: &AtomicBool,
        delta: &mut dyn FnMut(Value),
        timeout: Duration,
    ) -> std::result::Result<Value, String> {
        self.complete(body, cancel, delta, timeout)
            .map_err(|e| e.to_string())
    }

    pub fn complete(
        &self,
        mut body: Value,
        cancel: &AtomicBool,
        delta: &mut dyn FnMut(Value),
        timeout: Duration,
    ) -> std::result::Result<Value, ChatError> {
        let budget = Budget::new(cancel, timeout);
        let fields = body.as_object_mut().ok_or_else(Failure::invalid)?;
        fields.entry("stream").or_insert(Value::Bool(true));
        let (mut result, warning) =
            match self
                .chat_pool
                .complete(self.server(), &self.session, &body, budget, delta)?
            {
                Some(reply) => (reply.body, reply.warning),
                None => {
                    let response = self.session.open("POST", ROUTE, &body, budget)?;
                    let warning = response
                        .headers()
                        .get("X-Jarvis-Usage-Warning")
                        .and_then(|h| h.to_str().ok())
                        .map(http::clean_line);
                    (receive(response, budget, delta)?, warning)
                }
            };
        budget.check()?;
        if let Some(warning) = warning.filter(|w| !w.is_empty())
            && self
                .warned
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .insert(warning.clone())
        {
            result["usage_warning"] = json!(format!("Usage warning: {warning}"));
        }
        self.record_delivery(&body["messages"]);
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::ChatError;
    use crate::http;

    #[test]
    fn only_a_passing_failure_is_asked_again() {
        let lost = "The connection broke off.";
        for (status, code, message, reason) in [
            (0, "network", http::UNREACHABLE, "Cannot connect to Jarvis"),
            (0, "network", lost, "Connection dropped"),
            (0, "stream", "", "Connection dropped"),
            (502, "", "", "Server unavailable"),
            (530, "", "", "Server unavailable"),
            (503, "busy", "", "Jarvis is busy"),
            (502, "upstream", "", ""),
            (429, "", "", ""),
            (0, "timeout", "", ""),
            (0, "cancelled", "", ""),
        ] {
            let error = ChatError {
                status,
                code: code.into(),
                message: message.into(),
            };
            assert_eq!(error.passing().unwrap_or(""), reason, "{status} {code}");
        }
    }
}
