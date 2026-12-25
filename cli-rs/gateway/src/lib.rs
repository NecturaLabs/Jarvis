//! Synchronous client for a signed-in Jarvis device.
//!
//! Bind one gateway to each agent session. Callers own tool schemas, permission
//! decisions and the distinction between trusted instructions and outside data.
#![forbid(unsafe_code)]

mod auth;
pub mod callers;
mod chat;
mod chat_socket;
mod files;
mod http;
mod outlook;
mod research;
mod sites;
mod store;
mod tools;
mod usage;
#[cfg(feature = "voice")]
mod voice;
mod workspace;

pub use auth::{login, logout, normalize_server_url};
pub use chat::ChatError;
pub use jarvis_engine::SearchLimits;
pub use usage::format_usage_lines;
#[cfg(feature = "voice")]
pub use voice::VoiceSocket;
pub use workspace::artifact_path;

use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    path::PathBuf,
    sync::{Mutex, atomic::AtomicBool},
    time::Duration,
};

/// Read only the account binding, without constructing a network client.
pub fn saved_account(state: &std::path::Path) -> Result<String, String> {
    let (grant, _) = store::load(state)?;
    Ok(store::digest(&format!("{}\0{}", grant.server, grant.scope)))
}

/// Background work cannot renew an expired grant or follow a new account.
pub fn grant_current(state: &std::path::Path, account: &str) -> bool {
    store::load(state).is_ok_and(|(grant, _)| {
        grant.expires > store::unix_seconds()
            && store::digest(&format!("{}\0{}", grant.server, grant.scope)) == account
    })
}

/// A gateway pinned to the saved server and device grant across token rotations.
pub struct Gateway {
    session: auth::Session,
    chat_pool: chat_socket::ChatPool,
    warned: Mutex<HashSet<String>>,
    observed: HashMap<String, workspace::Revision>,
    in_chat: AtomicBool,
    disabled: HashSet<String>,
    for_callers: bool,
    text_budget: usize,
}

impl Gateway {
    pub fn new(state: PathBuf) -> Result<Self, String> {
        let (grant, _) = store::load(&state)?;
        // reqwest and ureq enable different rustls providers. Secure WebSockets
        // need an explicit default unless the embedding app already chose one.
        if rustls::crypto::CryptoProvider::get_default().is_none() {
            let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
        }
        Ok(Self {
            session: auth::Session::new(state, grant)?,
            chat_pool: chat_socket::ChatPool::default(),
            warned: Mutex::default(),
            observed: HashMap::new(),
            in_chat: AtomicBool::default(),
            disabled: HashSet::new(),
            for_callers: false,
            text_budget: 20_000,
        })
    }

    /// Pre-warm the persistent model WebSocket in the background (generates zero tokens).
    pub fn warm_chat(&self, cancel: &AtomicBool) {
        self.chat_pool.warm(self.server(), &self.session, cancel);
    }

    pub fn active(&self) -> bool {
        self.session.active().is_ok()
    }
    pub fn server(&self) -> &str {
        &self.session.server
    }

    /// Stable device grant ID, including for Python sign-ins predating login_id.
    pub fn scope(&self) -> String {
        self.session.scope.clone()
    }

    /// Server-bound account key used for ACP session compatibility.
    pub fn account(&self) -> String {
        store::digest(&format!("{}\0{}", self.server(), self.session.scope))
    }

    /// Issue a trusted, gateway-relative HTTP request. Never expose this primitive
    /// as a model tool. Tool calls go through `execute` after approval.
    pub fn request(
        &self,
        method: &str,
        route: &str,
        body: &Value,
        cancel: &AtomicBool,
    ) -> Result<Value, String> {
        Ok(self.session.json(method, route, body, cancel)?)
    }

    /// Fetch a bounded binary response, e.g. speech audio or the public VAD model.
    pub fn request_bytes(
        &self,
        method: &str,
        route: &str,
        body: &Value,
        cancel: &AtomicBool,
    ) -> Result<Vec<u8>, String> {
        let budget = http::Budget::new(cancel, Duration::from_secs(60));
        let response = self.session.open(method, route, body, budget)?;
        Ok(http::read(response, budget)?)
    }

    pub fn usage(&self, cancel: &AtomicBool) -> Result<Value, String> {
        self.request("GET", "/gateway/v1/usage", &Value::Null, cancel)
    }

    /// Best-effort display metadata for an editor without rotating the device grant.
    pub fn editor_model(&self, cancel: &AtomicBool) -> Option<Value> {
        self.session.editor_model(cancel).ok().flatten()
    }

    /// Public model metadata in gateway order, excluding duplicate and invalid IDs.
    pub fn models(&self, cancel: &AtomicBool) -> Result<Vec<Value>, String> {
        let response = self.request("GET", "/gateway/v1/models", &Value::Null, cancel)?;
        let list = response["data"].as_array().ok_or("Invalid model list")?;
        let mut seen = HashSet::new();
        let mut models = Vec::new();
        for entry in list {
            if let Some(id) = entry["id"].as_str()
                && !id.trim().is_empty()
                && http::clean_line(id) == id
                && seen.insert(id)
            {
                models.push(entry.clone());
            }
        }
        if models.is_empty() && !list.is_empty() {
            return Err("No valid model names".into());
        }
        Ok(models)
    }

    /// Check model state without requesting a completion or generating any tokens.
    pub fn probe(&self, selected: Option<&str>, cancel: &AtomicBool) -> Result<Value, String> {
        let start = http::now();
        let models = self.models(cancel)?;
        let latency = (http::now() - start).as_millis() as u64;
        let Some(model) = models
            .iter()
            .find(|v| v["id"].as_str() == selected)
            .or_else(|| models.first())
        else {
            return Ok(json!({"reachable":true,"latency_ms":latency,"state":"unloaded"}));
        };
        Ok(
            json!({"reachable":true,"latency_ms":latency,"name":model["id"],"display_name":model["display_name"].as_str(),
            "state":model["status"]["value"].as_str(),"context":model["context_length"].as_u64(),"pictures":model["vision"].as_bool()}),
        )
    }

    /// Clear observed revisions when changing project, permission mode or session.
    pub fn clear_revisions(&mut self) {
        self.observed.clear()
    }

    /// From now on this carries out only what the people in a call may have done, and tells the
    /// server that they ask. There is no way back.
    pub fn serve_callers(&mut self) {
        self.for_callers = true;
    }

    /// Use the same result limit and disabled tools as the calling agent, including
    /// indirect web and Reddit lookups.
    pub fn configure_tools(
        &mut self,
        text_budget: usize,
        disabled: impl IntoIterator<Item = impl Into<String>>,
    ) {
        self.clear_revisions();
        self.text_budget = text_budget;
        self.disabled = disabled.into_iter().map(Into::into).collect();
    }
}
