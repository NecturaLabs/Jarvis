//! Which windows belong to a process.

use std::{collections::HashMap, path::Path};

use jarvis_tools_desktop::{
    game,
    hyprland::{listing, workspace},
    windows::Identity,
};
use serde_json::Value;

pub struct Window {
    pub process: i64,
    pub title: String,
    pub class: String,
    /// The one it is on. Nothing when Hyprland names none, so it could be any.
    workspace: Option<String>,
    pub fullscreen: bool,
    /// Hyprland lists it as a game's.
    pub game: bool,
    pub identity: Identity,
}

impl Window {
    pub fn may_share_with(&self, other: &Self) -> bool {
        let (Some(own), Some(others)) = (&self.workspace, &other.workspace) else {
            return true;
        };
        own == others
    }
}

/// The windows Hyprland lists. Nothing when it does not answer; none without a session of its.
pub fn read(socket: Option<&Path>) -> Option<Vec<Window>> {
    if socket.is_none() {
        return Some(Vec::new());
    }
    let clients = listing(socket, "j/clients")?;
    let windows = clients.iter().map(|client| {
        let text = |key: &str| client.get(key).and_then(Value::as_str).unwrap_or_default();
        // An odd value counts as well, so that a fullscreen window is never missed.
        let is_full = |key: &str| match client.get(key) {
            Some(Value::Bool(full)) => *full,
            Some(Value::Number(mode)) => mode.is_u64() && mode.as_u64() != Some(0),
            _ => false,
        };
        Window {
            process: client
                .get("pid")
                .and_then(Value::as_i64)
                .unwrap_or_default(),
            title: text("title").to_owned(),
            class: text("class").to_owned(),
            workspace: workspace(client, "workspace").filter(|name| !name.is_empty()),
            fullscreen: is_full("fullscreen") || is_full("fullscreenClient"),
            game: game::is_marked(client),
            identity: Identity::of(client),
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
