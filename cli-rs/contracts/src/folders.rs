//! Where the client keeps what is the user's own.

use crate::{Json, TEXTS};
use std::path::{Path, PathBuf};

/// The client's folders. Nothing but a person, or a command that says so, deletes what is in them.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Folders {
    pub config: PathBuf,
    pub state: PathBuf,
    pub cache: PathBuf,
}

impl Folders {
    /// The folders for somebody whose home is `home` on `os`, with the environment as `lookup`.
    pub fn of(home: &Path, os: &str, lookup: impl Fn(&str) -> Option<PathBuf>) -> Self {
        let absolute = |key| lookup(key).filter(|p| p.is_absolute());
        let (config, state, cache) = if os == "windows" {
            let local =
                absolute("LOCALAPPDATA").unwrap_or_else(|| home.join("AppData").join("Local"));
            (
                absolute("APPDATA").unwrap_or_else(|| home.join("AppData").join("Roaming")),
                local.clone(),
                local,
            )
        } else if os == "macos" {
            let support = home.join("Library").join("Application Support");
            (
                support.clone(),
                support,
                home.join("Library").join("Caches"),
            )
        } else {
            (
                home.join(".config"),
                home.join(".local").join("state"),
                home.join(".cache"),
            )
        };
        let config = absolute("XDG_CONFIG_HOME").unwrap_or(config).join("jarvis");
        let state = absolute("XDG_STATE_HOME").unwrap_or(state).join("jarvis");
        let cache = absolute("XDG_CACHE_HOME")
            .map(|d| d.join("jarvis"))
            .unwrap_or_else(|| {
                if os == "windows" {
                    state.join("Cache")
                } else {
                    cache.join("jarvis")
                }
            });
        Self {
            config,
            state,
            cache,
        }
    }

    /// The folders of who runs this program, or nothing when they have no home.
    pub fn here() -> Option<Self> {
        let home = std::env::home_dir()?;
        Some(Self::of(&home, std::env::consts::OS, |key| {
            std::env::var_os(key).map(PathBuf::from)
        }))
    }

    /// What an uninstall says of them at the end.
    pub fn kept(&self) -> String {
        const SAID: Json = TEXTS.at("client_uninstall");
        const KEPT: &str = SAID.at("kept").words();
        const WHAT: [&str; 3] = [
            SAID.at("state").words(),
            SAID.at("config").words(),
            SAID.at("cache").words(),
        ];
        let mut lines = vec![KEPT.to_owned()];
        for (folder, what) in [&self.state, &self.config, &self.cache].iter().zip(WHAT) {
            lines.push(format!("  {}  ({what})", folder.display()));
        }
        lines.join("\n")
    }
}

/// How to delete what the client recorded, for while it can still be run.
pub const FORGET_FIRST: &str = TEXTS.at("client_uninstall").at("forget_first").words();
/// What is said to somebody who gives the `--purge-state` of earlier releases.
pub const NO_PURGE: &str = TEXTS.at("client_uninstall").at("no_purge").words();
