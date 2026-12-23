//! What both languages know and say of reminders (`contracts/schedule.json`).

use std::{collections::BTreeMap, sync::LazyLock};

use jarvis_tools_web::facts::fill;
use serde::Deserialize;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/schedule.json"))
        .expect("contracts/schedule.json holds every fact")
});

type Words = BTreeMap<String, String>;

#[derive(Deserialize)]
pub struct Facts {
    pub limits: Limits,
    pub days: Vec<String>,
    wrong: Words,
    due: Words,
    when: Words,
}

#[derive(Deserialize)]
pub struct Limits {
    pub seconds_under: i64,
    pub late_s: f64,
    pub late_reminder_s: f64,
    pub says_late_s: f64,
    pub minutes_under: i64,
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
