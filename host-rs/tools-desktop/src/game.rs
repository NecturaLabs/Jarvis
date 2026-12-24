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

#[cfg(test)]
mod tests {
    use std::{env, fs, process};

    use serde_json::json;

    use super::*;

    const ENTRIES: [(&str, &str); 7] = [
        (
            "editor",
            "Name=Editor\nExec=editor\nCategories=Development;\nStartupWMClass=Editor-Main",
        ),
        ("org.example.Chat", "Name=Chat\nExec=chat"),
        ("hidden-tool", "Name=Tool\nExec=tool\nNoDisplay=true"),
        (
            "chess",
            "Name=Chess\nExec=chess\nCategories=Game;BoardGame;",
        ),
        (
            "launcher",
            "Name=L\nExec=env WINEPREFIX=/x wine launcher.exe\nCategories=Utility;",
        ),
        (
            "shortcut",
            "Name=S\nExec=steam steam://rungameid/620\nCategories=Utility;",
        ),
        ("tool.exe", "Name=T\nExec=tool"),
    ];

    #[test]
    fn only_a_window_known_to_be_no_games_is_not_spared() {
        let folder = env::temp_dir().join(format!("jarvis-games-{}", process::id()));
        fs::create_dir_all(&folder).unwrap();
        for (name, entry) in ENTRIES {
            let entry = format!("[Desktop Entry]\nType=Application\n{entry}\n");
            fs::write(folder.join(format!("{name}.desktop")), entry).unwrap();
        }
        let folders = [folder.clone(), folder.join("missing")];
        let programs = Programs::new(&folders);
        let may = |class: &str| may_be(class, false, &programs);
        for class in [
            "Editor-Main",
            "editor",
            "org.example.Chat",
            "chat",
            "hidden-tool",
            "org.omarchy.btop",
            "chrome-example.com__-Default",
        ] {
            assert!(!may(class), "{class}");
            assert!(may_be(class, true, &programs), "{class}"); // Hyprland says that it is one
        }
        for class in [
            "chess",
            "launcher",
            "shortcut",
            "tool.exe",
            "",
            "unheard-of",
            "steam_app_620",
            "gamescope",
            "Game.EXE",
        ] {
            assert!(may(class), "{class}");
        }
        fs::remove_dir_all(&folder).unwrap();
    }

    #[test]
    fn hyprlands_own_marks_name_a_game() {
        let marked = |client: Value| is_marked(client.as_object().unwrap());
        assert!(marked(json!({"tags": ["shown", "game*"]})));
        assert!(marked(json!({"contentType": "game"})));
        for tags in [
            json!(null),
            json!("game"),
            json!([]),
            json!(["game-launcher*", 3]),
        ] {
            assert!(!marked(json!({"tags": tags, "contentType": "none"})));
        }
    }
}
