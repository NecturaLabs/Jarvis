//! Which windows belong to a process.

use std::{collections::HashMap, path::Path};

use jarvis_tools_desktop::hyprland::listing;
use serde_json::Value;

pub struct Window {
    pub process: i64,
    pub title: String,
    pub class: String,
}

/// The windows Hyprland lists. Nothing when it does not answer; none without a session of its.
pub fn read(socket: Option<&Path>) -> Option<Vec<Window>> {
    if socket.is_none() {
        return Some(Vec::new());
    }
    let clients = listing(socket, "j/clients")?;
    let windows = clients.iter().map(|client| {
        let text = |key: &str| client.get(key).and_then(Value::as_str).unwrap_or_default();
        Window {
            process: client
                .get("pid")
                .and_then(Value::as_i64)
                .unwrap_or_default(),
            title: text("title").to_owned(),
            class: text("class").to_owned(),
        }
    });
    Some(windows.collect())
}

/// The first window of each process.
pub fn by_process(windows: &[Window]) -> HashMap<u32, &Window> {
    let mut first = HashMap::new();
    for window in windows {
        if let Ok(process) = window.process.try_into() {
            first.entry(process).or_insert(window);
        }
    }
    first
}
