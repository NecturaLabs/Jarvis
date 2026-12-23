//! What Python and Rust must agree on, from `contracts/spotify.json`.

use std::{collections::HashMap, sync::LazyLock, time::Duration};

use jarvis_tools_web::facts::fill;
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::offered::Operation;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/spotify.json"))
        .expect("contracts/spotify.json holds every fact")
});

#[derive(Deserialize)]
pub struct Facts {
    pub api: String,
    pub token: String,
    pub authorize: String,
    pub scopes: Vec<String>,
    pub playlist_scopes: Vec<String>,
    pub limits: Limits,
    pub library: Vec<Part>,
    pub operations: HashMap<String, Operation>,
    said: HashMap<String, HashMap<String, String>>,
}

/// Seconds end in `_s`. The rest are counts, characters and likenesses.
#[derive(Deserialize)]
pub struct Limits {
    pub connect_s: f64,
    pub silence_s: f64,
    pub token_s: f64,
    pub expiry_margin_s: f64,
    /// How long a sign-in on this PC waits for the user, and how long for a request to its server.
    pub sign_in_s: f64,
    pub sign_in_idle_s: f64,
    pub retry_delay_s: f64,
    pub max_retry_after_s: f64,
    pub default_retry_after_s: f64,
    pub unknown_block_s: f64,
    pub quota_block_s: f64,
    pub max_block_s: f64,
    pub detail: usize,
    pub search_page: u64,
    pub playlist_page: u64,
    pub playlists: usize,
    pub saved_page: usize,
    pub liked_pages: usize,
    pub library_retry_s: f64,
    pub playlists_kept_s: f64,
    pub playlists_listed: usize,
    pub queue_s: f64,
    pub queued_kept_s: f64,
    pub song_s: f64,
    pub queue_lag_s: f64,
    pub named: usize,
    pub up_next: usize,
    pub spoken_name: usize,
    pub name_likeness: f64,
    pub name_tie: f64,
    pub name_exact: f64,
    pub wider_searches: u64,
    pub widen_s: f64,
    pub contained: usize,
    pub skip_polls: usize,
    pub play_polls: usize,
    pub settle_s: f64,
}

/// One list of the owner's library.
#[derive(Deserialize)]
pub struct Part {
    pub part: String,
    pub path: String,
    pub query: Map<String, Value>,
    /// The key to go into before `items`, or "".
    pub inside: String,
}

/// The words for `name`, with each `{key}` filled in.
pub fn say(about: &str, name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[about][name], with)
}

pub fn seconds(value: f64) -> Duration {
    Duration::try_from_secs_f64(value).unwrap_or_default()
}
