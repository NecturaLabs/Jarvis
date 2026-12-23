//! What both languages know and say of reminders (`contracts/schedule.json`).

use std::{collections::BTreeMap, sync::LazyLock};

use jarvis_tools_web::facts::fill;
use serde::Deserialize;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/schedule.json"))
        .expect("contracts/schedule.json holds every fact")
});

pub type Words = BTreeMap<String, String>;

#[derive(Deserialize)]
pub struct Facts {
    pub limits: Limits,
    pub days: Vec<String>,
    pub outcomes: Words,
    wrong: Words,
    said: Words,
    unread: Words,
    due: Words,
    when: Words,
}

#[derive(Deserialize)]
pub struct Limits {
    pub jobs: usize,
    pub text: usize,
    pub seconds_under: i64,
    pub late_s: f64,
    pub late_reminder_s: f64,
    pub says_late_s: f64,
    pub minutes_under: i64,
    pub every_minutes_min: i64,
    pub result_keep_s: f64,
    pub results: usize,
    pub origin: usize,
    /// How often the voice service looks, and by how much a clock is off that somebody has set.
    pub poll_s: f64,
}

pub fn wrong(name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.wrong[name], with)
}

pub fn due(name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.due[name], with)
}

pub fn when(name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.when[name], with)
}

pub fn said(name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[name], with)
}

/// Why nobody knows which jobs there are.
pub fn unread(name: &str) -> &'static str {
    &FACTS.unread[name]
}
