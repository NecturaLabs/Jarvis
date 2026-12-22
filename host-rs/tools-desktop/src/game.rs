//! Whether a fullscreen window may be a game's, which can crash when the windows around it change.
//!
//! A fullscreen editor or browser takes no harm, so a window is spared unless it is known to be another
//! program's: one whose class is that of an installed program that is no game, one of Omarchy's
//! terminal windows, or a web app's. What is not known counts as a game.

use std::sync::LazyLock;

use regex::Regex;
use serde_json::Value;

use crate::{
    entries::Programs,
    facts::{FACTS, whole},
    hyprland::Object,
};

/// A window that Steam or its compositor made for a game, and a Windows program's.
static CLASSES: LazyLock<Regex> = LazyLock::new(|| whole(&format!("(?i:{})", FACTS.games.classes)));
/// Omarchy's own terminal windows, and a site that a browser runs as an app. No entry names them.
static HARMLESS: LazyLock<Regex> = LazyLock::new(|| whole(&FACTS.games.harmless));

/// Whether Hyprland lists a window as a game: its content type, or Omarchy's `game` tag. A `*` ends a
/// tag that a window rule set.
pub fn is_marked(client: &Object) -> bool {
    let tags = client.get("tags").and_then(Value::as_array);
    let mut tags = tags.into_iter().flatten().filter_map(Value::as_str);
    client.get("contentType").and_then(Value::as_str) == Some("game")
        || tags.any(|tag| tag.trim_end_matches('*') == "game")
}

/// Whether a fullscreen window may be a game's, by its class and what Hyprland lists it as.
pub fn may_be(class: &str, marked: bool, programs: &Programs) -> bool {
    marked
        || class.is_empty()
        || CLASSES.is_match(class)
        || (!HARMLESS.is_match(class) && programs.is_game(class) != Some(false))
}
