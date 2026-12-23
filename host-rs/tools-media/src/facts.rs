//! What Python and Rust must agree on, from `contracts/media.json` and `contracts/files.json`.

use std::{collections::HashMap, path::Path, sync::LazyLock};

use jarvis_system::file::Refusal;
use jarvis_tools_web::facts::fill;
use serde::Deserialize;

pub static FACTS: LazyLock<Facts> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/media.json"))
        .expect("contracts/media.json holds every fact")
});

static FILES: LazyLock<Files> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/files.json"))
        .expect("contracts/files.json holds every fact")
});

#[derive(Deserialize)]
pub struct Facts {
    pub limits: Limits,
    /// What yt-dlp says, in small letters, when a site takes it for a bot.
    pub bot_check: String,
    said: HashMap<String, HashMap<String, String>>,
}

/// Seconds end in `_s`, sizes in `_bytes`. The rest are counts, pixels and characters.
#[derive(Deserialize)]
pub struct Limits {
    pub longest_s: u32,
    pub download_bytes: i64,
    pub download_s: f64,
    pub watched_s: u32,
    pub watched_bytes: i64,
    pub watched_download_s: f64,
    pub tries: usize,
    pub bot_check_wait_s: f64,
    pub file_bytes: u64,
    pub probe_s: f64,
    pub pass_s: f64,
    pub frames: u32,
    pub most_frames: u32,
    pub frame_side: u32,
    pub frame_bytes: u64,
    pub sound_hz: usize,
    pub piece_s: usize,
    pub search_s: usize,
    pub quiet: f64,
    pub hear_s: f64,
    pub hear_per_s: f64,
    pub transcript: usize,
    pub scene: f64,
    pub kept_output: usize,
    pub kept_probe: usize,
    pub memory: String,
    pub download_tasks: u32,
    pub watch_tasks: u32,
}

#[derive(Deserialize)]
struct Files {
    said: HashMap<String, String>,
}

/// The words for `name`, with each `{key}` filled in.
pub fn say(about: &str, name: &str, with: &[(&str, &str)]) -> String {
    fill(&FACTS.said[about][name], with)
}

/// Why a file was not opened, by its name alone.
pub fn unread(file: &Path, why: Refusal) -> String {
    fill(&FILES.said[why.name()], &[("path", &name(file))])
}

pub fn name(file: &Path) -> String {
    file.file_name()
        .map_or_else(String::new, |name| name.to_string_lossy().into_owned())
}
