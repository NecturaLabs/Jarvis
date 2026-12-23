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
    notes: Notes,
    persona: Persona,
    details: Details,
}

/// The notes: how long one may be, how many are kept, how long a change waits for the file, and what is
/// said of them.
#[derive(Deserialize)]
pub struct Notes {
    pub characters: usize,
    pub kept: usize,
    wait_s: f64,
    pub refused: String,
    said: HashMap<String, String>,
}

impl Notes {
    pub fn wait(&self) -> Duration {
        Duration::from_secs_f64(self.wait_s)
    }

    pub fn say(&self, name: &str, with: &[(&str, &str)]) -> String {
        fill(&self.said[name], with)
    }
}

pub fn notes() -> &'static Notes {
    &FACTS.notes
}

/// The style: how long it may be, how long a change waits for the file, and what is said of it.
#[derive(Deserialize)]
pub struct Persona {
    pub characters: usize,
    wait_s: f64,
    refused: HashMap<String, String>,
    said: HashMap<String, String>,
}

impl Persona {
    pub fn wait(&self) -> Duration {
        Duration::from_secs_f64(self.wait_s)
    }

    pub fn refused(&self, why: &str) -> &str {
        &self.refused[why]
    }

    pub fn say(&self, name: &str, with: &[(&str, &str)]) -> String {
        fill(&self.said[name], with)
    }
}

pub fn persona() -> &'static Persona {
    &FACTS.persona
}

/// What is said of the details of who the user is. What each may be is in the settings.
#[derive(Deserialize)]
pub struct Details {
    refused: String,
    said: HashMap<String, String>,
}

impl Details {
    pub fn refused(&self, with: &[(&str, &str)]) -> String {
        fill(&self.refused, with)
    }

    pub fn say(&self, name: &str, with: &[(&str, &str)]) -> String {
        fill(&self.said[name], with)
    }
}

pub fn details() -> &'static Details {
    &FACTS.details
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
