//! The words of these tools, from `contracts/memory_tools.json`.

use std::{collections::HashMap, sync::LazyLock, time::Duration};

use jarvis_tools_web::facts::fill;
use serde::Deserialize;

static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/memory_tools.json"))
        .expect("contracts/memory_tools.json holds every fact")
});

#[derive(Deserialize)]
struct Facts {
    wrapper: String,
    recall_s: f64,
    refused: HashMap<String, String>,
    said: HashMap<String, String>,
}

/// The origin named on the marks around the user's own memories.
pub fn wrapper() -> &'static str {
    &FACTS.wrapper
}

/// How long a request waits for its memories at most.
pub fn recall_limit() -> Duration {
    Duration::from_secs_f64(FACTS.recall_s)
}

pub fn refused(why: &str) -> &'static str {
    &FACTS.refused[why]
}

pub fn say(name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[name], with)
}
