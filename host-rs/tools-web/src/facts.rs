//! What Python and Rust must agree on, from `contracts/web.json`.

use std::{collections::HashMap, sync::LazyLock, time::Duration};

use serde::Deserialize;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/web.json"))
        .expect("contracts/web.json holds every fact")
});

#[derive(Deserialize)]
pub struct Facts {
    pub user_agent: String,
    pub accept: String,
    pub services: Services,
    pub limits: Limits,
    pub proxy: ProxyLimits,
    pub forecast: Forecast,
    pub outgoing: crate::outgoing::Limits,
    pub countries: Countries,
    pub regions: Regions,
    said: HashMap<String, HashMap<String, String>>,
}

#[derive(Deserialize)]
pub struct Services {
    pub forecast: String,
    pub geocode: String,
    pub reddit: String,
}

#[derive(Deserialize)]
pub struct Limits {
    pub redirects: usize,
    pub page_s: f64,
    pub answer_bytes: usize,
    pub answer_s: f64,
    pub name_s: f64,
    pub connect_s: f64,
    pub read_s: f64,
    pub plain_hosts: usize,
    pub widest_link_v4: u8,
    pub widest_link_v6: u8,
    pub search_title: usize,
    pub search_snippet: usize,
    pub search_refusals: usize,
    pub search_reason: usize,
    pub search_answers: usize,
    pub search_answer: usize,
    pub search_engine: usize,
    pub search_s: f64,
    pub search_connect_s: f64,
    pub reddit_posts: usize,
    pub reddit_comments: usize,
    pub reddit_short_busy_s: f64,
    pub reddit_busy_s: f64,
    pub reddit_busy_max_s: f64,
    pub reddit_gap_s: f64,
    pub reddit_kept_s: f64,
    pub reddit_kept: usize,
    pub forecast_days: usize,
    pub place_choices: usize,
}

#[derive(Deserialize)]
pub struct Forecast {
    pub current: String,
    pub daily: String,
    pub hourly: String,
    pub conditions: HashMap<String, String>,
    pub states: Vec<String>,
    pub units: HashMap<String, String>,
    pub winds: HashMap<String, Wind>,
    pub worth_rain: i64,
    pub worth_saying: f64,
}

#[derive(Deserialize)]
pub struct Wind {
    pub words: String,
    pub strong: f64,
}

#[derive(Deserialize)]
pub struct Countries {
    pub also: HashMap<String, String>,
    pub principal: Vec<String>,
}

#[derive(Deserialize)]
pub struct Regions {
    pub rows: Vec<Region>,
    pub countries: HashMap<String, Vec<String>>,
    pub need_a_word: Vec<String>,
    pub kinds: HashMap<String, String>,
}

/// What the proxy of a sandbox lets through at once, and how long it waits.
#[derive(Deserialize)]
pub struct ProxyLimits {
    pub head_bytes: usize,
    pub head_s: f64,
    pub idle_s: f64,
    /// A connection this quiet gives up its place to a new one, when all are taken.
    pub evict_quiet_s: f64,
    pub linger_s: f64,
    pub lingering: usize,
    pub connections: usize,
    /// Of those, the ones that have not shown the credential.
    pub pending: usize,
    pub lookups: usize,
}

/// A state, province or territory, answered at its main city.
#[derive(Deserialize)]
pub struct Region {
    pub name: String,
    pub country: String,
    pub city: String,
    pub latitude: f64,
    pub longitude: f64,
    pub zone: String,
}

/// The words for `name`, with each `{key}` filled in.
pub fn say(about: &str, name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[about][name], with)
}

/// Words with nothing to fill in.
pub fn plain(about: &str, name: &str) -> &'static str {
    &FACTS.said[about][name]
}

/// Fills in each `{key}` of `words`. What is filled in is not looked at again.
pub fn fill(words: &str, with: &[(&str, &str)]) -> String {
    let mut rest = words;
    let mut filled = String::with_capacity(words.len());
    while let Some((before, after)) = rest.split_once('{') {
        filled.push_str(before);
        let (key, after) = after.split_once('}').unwrap_or((after, ""));
        if let Some((_, value)) = with.iter().find(|(name, _)| *name == key) {
            filled.push_str(value);
        }
        rest = after;
    }
    filled + rest
}

pub fn seconds(value: f64) -> Duration {
    Duration::from_secs_f64(value)
}
