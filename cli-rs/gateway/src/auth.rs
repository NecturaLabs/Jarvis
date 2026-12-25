use jarvis_contracts::TEXTS;
use std::{
    path::{Path, PathBuf},
    sync::{Mutex, atomic::AtomicBool},
    thread::{self, JoinHandle},
    time::Duration,
};

use reqwest::{Client, Response, Url};
use serde_json::{Value, json};

use crate::{
    http::{self, Budget, Failure, Result, now},
    store::{self, Grant},
};

const TOKEN: &str = "/device/token";
const DEVICE: &str = "urn:ietf:params:oauth:grant-type:device_code";
const AUTH_TIMEOUT: Duration = Duration::from_secs(15);
static NEVER: AtomicBool = AtomicBool::new(false);
const EXPIRED: &str = "Sign-in code expired. Run jarvis login again.";

/// Validate an HTTPS gateway or a loopback test server, retaining a base path.
pub fn normalize_server_url(raw: &str) -> std::result::Result<String, String> {
    const BAD: &str = const { TEXTS.at("server_address").at("bad").words() };
    let raw = raw.trim().trim_end_matches('/');
    let (scheme, rest) = raw.split_once("://").ok_or(BAD)?;
    let (authority, path) = rest.split_at(rest.find('/').unwrap_or(rest.len()));
    if authority.is_empty()
        || authority.contains(['@', '%'])
        || raw.contains(['?', '#', '\\'])
        || raw.chars().any(|c| c.is_whitespace() || c.is_control())
        || path.split('/').any(|s| {
            matches!(
                s.to_ascii_lowercase().replace("%2e", ".").as_str(),
                "." | ".."
            )
        })
    {
        return Err(BAD.into());
    }
    let url = Url::parse(raw).map_err(|_| BAD)?;
    let scheme = scheme.to_ascii_lowercase();
    let authority = authority.to_ascii_lowercase();
    let host = url.host_str().ok_or(BAD)?;
    if scheme != "https"
        && !(scheme == "http"
            && matches!(host, "localhost" | "127.0.0.1" | "[::1]")
            && (authority == host
                || authority
                    .strip_prefix(host)
                    .is_some_and(|port| port.starts_with(':'))))
    {
        return Err(const { TEXTS.at("server_address").at("insecure").words() }.into());
    }
    Ok(format!("{scheme}://{authority}{path}"))
}

pub(crate) struct Session {
    pub server: String,
    pub scope: String,
    state: PathBuf,
    http: Client,
    pending: Mutex<Vec<JoinHandle<Result<()>>>>,
}

impl Drop for Session {
    fn drop(&mut self) {
        for worker in self
            .pending
            .get_mut()
            .unwrap_or_else(|e| e.into_inner())
            .drain(..)
        {
            let _ = worker.join();
        }
    }
}

impl Session {
    pub fn new(state: PathBuf, grant: Grant) -> Result<Self> {
        Ok(Self {
            server: grant.server,
            scope: grant.scope,
            state,
            http: http::client()?,
            pending: Mutex::default(),
        })
    }

    pub(super) fn active(&self) -> Result<(Grant, Vec<u8>)> {
        let (grant, bytes) = store::load(&self.state)?;
        if grant.server != self.server || grant.scope != self.scope {
            return Err(store::changed());
        }
        Ok((grant, bytes))
    }

    fn rotate(&self, previous: &[u8], budget: Budget<'_>) -> Result<Grant> {
        // A duplicate refresh revokes the device. Check again after acquiring the shared lease.
        let lease = store::lock(&self.state, "rotate", budget)?;
        let (current, bytes) = self.active()?;
        if bytes != previous {
            return Ok(current);
        }
        store::writable(&self.state)?;
        let state = self.state.clone();
        let client = self.http.clone();
        budget.check()?;
        // Once sent, finish the comparison and atomic save even after prompt cancellation.
        let worker = thread::Builder::new()
            .name("jarvis-refresh".into())
            .spawn(move || {
                let _lease = lease;
                let token = device(
                    &client,
                    &current.server,
                    TOKEN,
                    &json!({
                        "grant_type":"refresh_token","refresh_token":current.refresh,
                    }),
                    Budget::new(&NEVER, AUTH_TIMEOUT),
                )
                .map_err(|mut failure| {
                    // Only the grant request was dispatched, never the pending tool.
                    failure.dispatched = false;
                    if matches!(failure.code.as_str(), "invalid_grant" | "invalid_token") {
                        failure.message =
                            "This computer's sign-in is no longer valid. Run jarvis login again."
                                .into();
                    }
                    failure
                })?;
                let next = Grant::from_token(&current.server, &token, Some(&current.scope))
                    .map_err(|_| {
                        Failure::new(
                            "invalid_token",
                            "Invalid sign-in response. Run jarvis login.",
                        )
                    })?;
                store::save(
                    &state,
                    Some(&bytes),
                    &next,
                    Budget::new(&NEVER, Duration::from_secs(21)),
                )
            })
            .map_err(|_| Failure::new("storage", "Could not start sign-in refresh."))?;
        while !worker.is_finished() {
            if let Err(error) = budget.pause(Duration::from_millis(10)) {
                let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
                pending.retain(|worker| !worker.is_finished());
                pending.push(worker);
                return Err(error);
            }
        }
        worker
            .join()
            .map_err(|_| Failure::new("storage", "Could not finish sign-in refresh."))??;
        Ok(self.active()?.0)
    }

    pub fn open(
        &self,
        method: &str,
        route: &str,
        body: &Value,
        budget: Budget<'_>,
    ) -> Result<Response> {
        let path = route.split('?').next().unwrap_or_default();
        if !matches!(method, "GET" | "POST")
            || !path.starts_with("/gateway/v1/")
            || path.split('/').any(|s| matches!(s, "." | ".."))
            || path.contains(['%', '\\', '#'])
            || route.chars().any(char::is_control)
        {
            return Err(Failure::new("invalid_request", "Invalid gateway request."));
        }
        let chat = method == "POST" && path == "/gateway/v1/chat/completions";
        self.authenticated(budget, chat, |access| {
            let url = format!("{}{route}", self.server);
            let request = if method == "GET" {
                self.http.get(url)
            } else {
                self.http.post(url).json(body)
            }
            .bearer_auth(access);
            http::send(request, budget)
        })
    }

    /// Sends a file as it is.
    pub(crate) fn send_bytes(
        &self,
        route: &str,
        data: &[u8],
        budget: Budget<'_>,
    ) -> Result<Response> {
        self.authenticated(budget, false, |access| {
            let request = self
                .http
                .post(format!("{}{route}", self.server))
                .header("Content-Type", "application/octet-stream")
                .body(data.to_vec())
                .bearer_auth(access);
            http::send(request, budget)
        })
    }

    pub(crate) fn authenticated<T>(
        &self,
        budget: Budget<'_>,
        chat: bool,
        send: impl Fn(&str) -> Result<T>,
    ) -> Result<T> {
        let mut refreshed = false;
        let mut pauses = [Duration::from_millis(350), Duration::from_secs(1)].into_iter();
        loop {
            budget.check()?;
            let (mut grant, bytes) = self.active()?;
            if !refreshed && grant.expires <= store::unix_seconds() + 60.0 {
                grant = self.rotate(&bytes, budget)?;
            }
            match send(&grant.access) {
                Ok(response) => return Ok(response),
                Err(error) if error.status == 401 && !refreshed => {
                    let (active, snapshot) = self.active()?;
                    if active.access == grant.access {
                        self.rotate(&snapshot, budget)?;
                    }
                    refreshed = true;
                }
                Err(error) if chat && error.retry.is_some() => {
                    let Some(delay) = pauses.next() else {
                        return Err(error);
                    };
                    let wait = delay.max(error.retry.unwrap_or_default());
                    if now() + wait >= budget.end {
                        return Err(error);
                    }
                    budget.pause(wait)?;
                }
                Err(error) => return Err(error),
            }
        }
    }

    // Editor labels are optional. Opening a thread must never refresh a
    // grant, queue retries or occupy the editor transport past its deadline.
    pub(super) fn editor_model(&self, cancel: &AtomicBool) -> Result<Option<Value>> {
        let budget = Budget::new(cancel, Duration::from_secs(2));
        let (grant, _) = self.active()?;
        if grant.expires <= store::unix_seconds() {
            return Ok(None);
        }
        let request = self
            .http
            .get(format!("{}/gateway/v1/models", self.server))
            .bearer_auth(grant.access);
        let body = http::object(http::send(request, budget)?, budget)?;
        Ok(body["data"].get(0).filter(|row| row.is_object()).cloned())
    }

    pub fn json(
        &self,
        method: &str,
        route: &str,
        body: &Value,
        cancel: &AtomicBool,
    ) -> Result<Value> {
        let timeout = match route {
            "/gateway/v1/models" => 10,
            "/gateway/v1/usage" => 15,
            _ => 30,
        };
        let budget = Budget::new(cancel, Duration::from_secs(timeout));
        let response = self.open(method, route, body, budget)?;
        http::object(response, budget)
    }
}

fn device(
    client: &Client,
    server: &str,
    route: &str,
    body: &Value,
    budget: Budget<'_>,
) -> Result<Value> {
    let request = client.post(format!("{server}{route}")).json(body);
    let response = http::send(request, budget)?;
    http::object(response, budget)
}

fn poll(client: &Client, server: &str, start: &Value, cancel: &AtomicBool) -> Result<Value> {
    let code = start["device_code"]
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or_else(Failure::invalid)?;
    let body = json!({"grant_type":DEVICE,"device_code":code});
    let expires = start["expires_in"].as_u64().unwrap_or(600).clamp(1, 3600);
    let mut interval = start["interval"].as_u64().unwrap_or(5).clamp(1, expires);
    let deadline = now() + Duration::from_secs(expires);
    loop {
        if now() >= deadline {
            return Err(Failure::new("expired_token", EXPIRED));
        }
        let mut budget = Budget::new(cancel, AUTH_TIMEOUT);
        budget.end = budget.end.min(deadline);
        match device(client, server, TOKEN, &body, budget) {
            Ok(token) => return Grant::from_token(server, &token, None),
            Err(error) if error.status == 400 && error.code == "authorization_pending" => (),
            Err(error) if error.status == 400 && error.code == "slow_down" => interval += 5,
            Err(error)
                if error.code == "expired_token"
                    || (error.code == "timeout" && now() >= deadline) =>
            {
                return Err(Failure::new("expired_token", EXPIRED));
            }
            Err(error) => return Err(error),
        }
        Budget::new(cancel, Duration::from_secs(expires + 1))
            .pause(Duration::from_secs(interval).min(deadline.saturating_sub(now())))?;
    }
}

/// Sign in with a browser code. The callback receives printable instructions only.
pub fn login(
    state: &Path,
    server: &str,
    if_needed: bool,
    show: &mut dyn FnMut(&str),
    cancel: &AtomicBool,
) -> std::result::Result<(), String> {
    let server = normalize_server_url(server)?;
    let mut previous = store::snapshot(state)?;
    if if_needed && let Some(bytes) = &previous {
        let saved = Grant::parse(bytes).map_err(|_| {
            format!("Saved sign-in is invalid. To replace it, run jarvis login --server {server}")
        })?;
        if saved.server != server {
            return Err("Already signed in elsewhere. Run jarvis logout to switch.".into());
        }
        let session = Session::new(state.into(), saved)?;
        match session.json("GET", "/gateway/v1/usage", &Value::Null, cancel) {
            Ok(_) => {
                session.active()?;
                show("Already signed in.");
                return Ok(());
            }
            Err(e)
                if matches!(e.status, 400 | 401)
                    && matches!(e.code.as_str(), "invalid_token" | "invalid_grant") =>
            {
                // Verification can itself rotate the same device's credentials.
                previous = Some(session.active()?.1);
            }
            Err(e) => return Err(e.into()),
        }
    }
    let client = http::client()?;
    let start = device(
        &client,
        &server,
        "/device/start",
        &json!({
            "name":"computer", "system":std::env::consts::OS, "version":env!("CARGO_PKG_VERSION")
        }),
        Budget::new(cancel, AUTH_TIMEOUT),
    )?;
    let link = start["verification_uri_complete"]
        .as_str()
        .filter(|s| !s.is_empty())
        .or_else(|| start["verification_uri"].as_str())
        .ok_or_else(Failure::invalid)?;
    let code = start["user_code"]
        .as_str()
        .filter(|s| {
            !s.is_empty()
                && s.len() <= 64
                && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        })
        .ok_or_else(Failure::invalid)?;
    if link.len() > 2048
        || link.chars().any(|c| c.is_control() || c.is_whitespace())
        || normalize_server_url(link.split('?').next().unwrap_or_default()).is_err()
    {
        return Err(Failure::invalid().into());
    }
    show(&format!("Open {link}"));
    show(&format!("Code {code}"));
    show("Check that the code matches and press Allow in your browser.");
    let data = poll(&client, &server, &start, cancel)?;
    store::save(
        state,
        previous.as_deref(),
        &data,
        Budget::new(cancel, Duration::from_secs(21)),
    )?;
    show(&format!("Signed in to {server}."));
    Ok(())
}

/// Clear the local grant even if the server cannot acknowledge revocation.
pub fn logout(state: &Path) -> std::result::Result<Value, String> {
    if store::snapshot(state)?.is_none() {
        return Ok(json!({"signed_out":false,"server":null,"revoked":false}));
    }
    let budget = Budget::new(&NEVER, Duration::from_secs(35));
    let _lease = store::lock(state, "rotate", budget)?;
    let Some(bytes) = store::snapshot(state)? else {
        return Ok(json!({"signed_out":false,"server":null,"revoked":false}));
    };
    let grant = Grant::parse(&bytes)?;
    let revoked = http::client()
        .and_then(|http| {
            let request = http
                .post(format!("{}/device/logout", grant.server))
                .bearer_auth(&grant.access)
                .json(&json!({"refresh_token":grant.refresh}));
            http::send(request, Budget::new(&NEVER, Duration::from_secs(10)))
        })
        .is_ok();
    store::clear(state, &bytes, budget)?;
    Ok(json!({"signed_out":true,"server":grant.server,"revoked":revoked}))
}
