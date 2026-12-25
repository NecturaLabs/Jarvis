//! Bounded I/O. Only a failure establishing the connection proves non-delivery.
use std::{
    sync::{
        OnceLock,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::Duration,
};

use reqwest::{Client, RequestBuilder, Response, header::HeaderMap};
use serde_json::Value;
use tokio::runtime::{Builder, Handle, Runtime};

use crate::usage::reset_time;

pub(crate) const MAX_RESPONSE: usize = 16 * 1024 * 1024;
const TICK: Duration = Duration::from_millis(20);
pub(crate) const UNREACHABLE: &str = "Could not connect to Jarvis.";
const LOST: &str = "The connection to Jarvis broke off. This step may still have gone through, so check before repeating it.";

#[derive(Debug)]
pub(crate) struct Failure {
    pub code: String,
    pub message: String,
    pub status: u16,
    pub retry: Option<Duration>,
    pub dispatched: bool,
}

impl Failure {
    pub fn new(code: &str, message: impl Into<String>) -> Self {
        Self {
            code: code.to_owned(),
            message: message.into(),
            status: 0,
            retry: None,
            dispatched: false,
        }
    }

    pub fn sent(mut self) -> Self {
        self.dispatched = true;
        self
    }

    pub fn invalid() -> Self {
        Self::new(
            "invalid_response",
            "Gateway returned an unexpected response.",
        )
        .sent()
    }

    pub fn lost() -> Self {
        Self::new("network", LOST).sent()
    }

    pub fn unreachable() -> Self {
        let mut failure = Self::new("network", UNREACHABLE);
        failure.retry = Some(Duration::ZERO);
        failure
    }

    pub(crate) fn refusal(status: u16, headers: &HeaderMap, body: &Value) -> Self {
        let error = &body["error"];
        // The file and site routes answer with a sentence where others give a code.
        let sentence = error.as_str().filter(|s| s.contains(' '));
        let code = error["code"]
            .as_str()
            .or_else(|| error["type"].as_str())
            .or_else(|| error.as_str().filter(|_| sentence.is_none()))
            .unwrap_or("");
        let mut message = error["message"]
            .as_str()
            .or(sentence)
            .or_else(|| body["error_description"].as_str())
            .or_else(|| body["message"].as_str())
            .map(clean_line)
            .filter(|msg| !msg.is_empty())
            .unwrap_or_else(|| match (status, code) {
                (429, _) => "Usage limit reached.".into(),
                (_, "access_denied") => "Sign-in was denied in the browser.".into(),
                _ => format!("Gateway returned HTTP {status}."),
            });
        if status == 429
            && let Some(reset) = error["resets_at"]
                .as_f64()
                .or_else(|| body["resets_at"].as_f64())
            && let Some(clock) = reset_time(reset, false)
            && !message.contains(&clock)
        {
            message = format!(
                "{}. Resets at {clock} local time.",
                message.trim_end_matches('.')
            );
        }
        let mut result = Self::new(code, message).sent();
        result.status = status;
        let undispatched = (status == 409 && code == "busy")
            || (status == 503
                && matches!(code, "busy" | "upstream")
                && headers
                    .get("Jarvis-Dispatch")
                    .is_some_and(|v| v == "not-started"));
        if undispatched
            && let Some(delay) = headers.get("Retry-After").and_then(|v| v.to_str().ok())
            && delay.len() <= 5
            && delay.bytes().all(|b| b.is_ascii_digit())
            && let Ok(seconds @ 0..=10) = delay.parse::<u64>()
        {
            result.retry = Some(Duration::from_secs(seconds));
        }
        result
    }
}

impl From<Failure> for String {
    fn from(failure: Failure) -> Self {
        failure.message
    }
}

pub(crate) type Result<T> = std::result::Result<T, Failure>;

pub(crate) fn clean_line(value: &str) -> String {
    value
        .chars()
        .take(1024)
        .map(|c| {
            if c.is_control() || matches!(c, '\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}') {
                ' '
            } else {
                c
            }
        })
        .collect::<String>()
        .trim()
        .to_owned()
}

#[cfg(target_os = "linux")]
pub(crate) fn now() -> Duration {
    // Include time suspended in the turn deadline.
    let clock = rustix::time::clock_gettime(rustix::time::ClockId::Boottime);
    Duration::new(clock.tv_sec as u64, clock.tv_nsec as u32)
}

#[cfg(not(target_os = "linux"))]
pub(crate) fn now() -> Duration {
    static EPOCH: OnceLock<std::time::Instant> = OnceLock::new();
    EPOCH.get_or_init(std::time::Instant::now).elapsed()
}

#[derive(Clone, Copy)]
pub(crate) struct Budget<'a> {
    pub end: Duration,
    pub cancel: &'a AtomicBool,
}

impl<'a> Budget<'a> {
    pub fn new(cancel: &'a AtomicBool, timeout: Duration) -> Self {
        Self {
            end: now().saturating_add(timeout),
            cancel,
        }
    }

    pub fn check(&self) -> Result<()> {
        if self.cancel.load(Ordering::Acquire) {
            return Err(Failure::new("cancelled", "Request cancelled."));
        }
        if now() >= self.end {
            return Err(Failure::new(
                "timeout",
                "The request deadline passed. Check progress.",
            ));
        }
        Ok(())
    }

    pub fn pause(&self, delay: Duration) -> Result<()> {
        let resume = now().saturating_add(delay).min(self.end);
        while now() < resume {
            self.check()?;
            thread::sleep(TICK.min(resume.saturating_sub(now())));
        }
        self.check()
    }

    // Poll a pinned future so a timeout tick never reissues a POST or loses bytes.
    pub fn wait<T: Send>(&self, io: impl Future<Output = T> + Send) -> Result<T> {
        static RUNTIME: OnceLock<std::io::Result<Runtime>> = OnceLock::new();
        let runtime = RUNTIME
            .get_or_init(|| {
                Builder::new_multi_thread()
                    .worker_threads(2)
                    .enable_all()
                    .build()
            })
            .as_ref()
            .map_err(|_| Failure::new("network", "Cannot start the gateway client."))?;
        let run = || {
            runtime.block_on(async {
                let mut io = std::pin::pin!(io);
                loop {
                    self.check()?;
                    let tick = TICK.min(self.end.saturating_sub(now()));
                    if let Ok(result) = tokio::time::timeout(tick, io.as_mut()).await {
                        self.check()?;
                        return Ok(result);
                    }
                }
            })
        };
        if Handle::try_current().is_ok() {
            // Synchronous callers can themselves be hosted by an async editor.
            thread::scope(|s| s.spawn(run).join().map_err(|_| Failure::lost())?)
        } else {
            run()
        }
    }
}

pub(crate) fn client() -> Result<Client> {
    Client::builder()
        .no_proxy()
        .tcp_nodelay(true)
        .redirect(reqwest::redirect::Policy::none())
        .retry(reqwest::retry::never())
        .pool_max_idle_per_host(0)
        .connect_timeout(Duration::from_secs(4))
        .build()
        .map_err(|_| Failure::new("network", "Cannot configure the gateway client."))
}

pub(crate) fn send(request: RequestBuilder, budget: Budget<'_>) -> Result<Response> {
    budget.check()?;
    let response = budget
        .wait(request.send())
        .map_err(Failure::sent)?
        .map_err(|error| {
            if error.is_connect() {
                Failure::unreachable()
            } else {
                Failure::lost()
            }
        })?;
    if response.status().is_success() {
        return Ok(response);
    }
    let status = response.status().as_u16();
    let headers = response.headers().clone();
    let bytes = read(response, budget)?;
    let body = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    Err(Failure::refusal(status, &headers, &body))
}

pub(crate) fn read(response: Response, budget: Budget<'_>) -> Result<Vec<u8>> {
    read_up_to(response, budget, MAX_RESPONSE)
}

pub(crate) fn read_up_to(
    mut response: Response,
    budget: Budget<'_>,
    most: usize,
) -> Result<Vec<u8>> {
    budget
        .wait(async {
            let mut bytes = Vec::new();
            while let Some(chunk) = response.chunk().await.map_err(|_| Failure::lost())? {
                budget.check()?;
                if bytes.len() + chunk.len() > most {
                    return Err(Failure::new(
                        "too_large",
                        "Gateway response exceeded the size limit.",
                    ));
                }
                bytes.extend_from_slice(&chunk);
            }
            Ok(bytes)
        })
        .and_then(|result| result)
        .map_err(Failure::sent)
}

pub(crate) fn object(response: Response, budget: Budget<'_>) -> Result<Value> {
    parse_object(&read(response, budget)?)
}

pub(crate) fn parse_object(bytes: &[u8]) -> Result<Value> {
    serde_json::from_slice::<Value>(bytes)
        .ok()
        .filter(Value::is_object)
        .ok_or_else(Failure::invalid)
}

#[cfg(test)]
mod tests {
    use super::*;
    use jarvis_contracts::CHOICES;
    use reqwest::header::HeaderName;

    #[test]
    fn every_refusal_the_server_gives_is_understood() {
        const GATEWAY: [&str; 9] = CHOICES.at("gateway_error").list();
        const SIGN_IN: [&str; 6] = CHOICES.at("sign_in_error").list();
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/gateway_errors.json"))
                .unwrap();
        let mut seen = vec![];
        for case in cases.as_array().unwrap() {
            let headers = case["headers"]
                .as_object()
                .unwrap()
                .iter()
                .map(|(name, value)| {
                    let name = HeaderName::from_bytes(name.as_bytes()).unwrap();
                    (name, value.as_str().unwrap().parse().unwrap())
                })
                .collect();
            let status = case["status"].as_u64().unwrap() as u16;
            let failure = Failure::refusal(status, &headers, &case["body"]);
            assert_eq!(failure.code, case["code"], "{case}");
            assert_eq!(failure.message, case["message"], "{case}");
            assert_eq!(
                failure.retry.map(|wait| wait.as_secs()),
                case["retry_s"].as_u64(),
                "{case}"
            );
            seen.push(failure.code);
        }
        for code in GATEWAY.into_iter().chain(SIGN_IN) {
            assert!(seen.iter().any(|s| s == code), "no case for {code}");
        }
    }
}
