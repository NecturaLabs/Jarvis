//! Where a user's settings, state and caches are. `contracts/cases/folders.json` holds this and
//! `jarvis/paths.py` to the same folders.
use std::path::{Path, PathBuf};

/// The folders that hold those of all programs.
#[derive(Debug, PartialEq, Eq)]
pub struct Folders {
    pub config: PathBuf,
    pub state: PathBuf,
    pub cache: PathBuf,
}

impl Folders {
    /// The folders of the user who runs this, or None without a home folder.
    pub fn of_user() -> Option<Self> {
        let given = |name: &str| std::env::var_os(name).map(PathBuf::from);
        Some(Self::of(
            &std::env::home_dir()?,
            std::env::consts::OS,
            given,
        ))
    }

    /// The folders on the system `os` (`std::env::consts::OS`). A variable counts only with a whole
    /// path.
    pub fn of(home: &Path, os: &str, given: impl Fn(&str) -> Option<PathBuf>) -> Self {
        let set = |name: &str| given(name).filter(|path| path.is_absolute());
        let (config, state, cache) = match os {
            "windows" => {
                let data = home.join("AppData");
                let local = set("LOCALAPPDATA").unwrap_or_else(|| data.join("Local"));
                let roaming = set("APPDATA").unwrap_or_else(|| data.join("Roaming"));
                (roaming, local.clone(), local)
            }
            "macos" => {
                let library = home.join("Library");
                let support = library.join("Application Support");
                (support.clone(), support, library.join("Caches"))
            }
            _ => (
                home.join(".config"),
                home.join(".local").join("state"),
                home.join(".cache"),
            ),
        };
        Self {
            config: set("XDG_CONFIG_HOME").unwrap_or(config),
            state: set("XDG_STATE_HOME").unwrap_or(state),
            cache: set("XDG_CACHE_HOME").unwrap_or(cache),
        }
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use serde_json::Value;

    /// `tests/test_shared_files.py` holds `jarvis/paths.py` to the same file.
    #[test]
    fn folders_are_where_the_shared_cases_say() {
        let cases: Value =
            serde_json::from_str(include_str!("../../../contracts/cases/folders.json")).unwrap();
        for case in cases["cases"].as_array().unwrap() {
            let given = |name: &str| case["given"][name].as_str().map(PathBuf::from);
            let home = Path::new(cases["home"].as_str().unwrap());
            let found = Folders::of(home, case["os"].as_str().unwrap(), given);
            let said = |name: &str| PathBuf::from(case[name].as_str().unwrap());
            assert_eq!(found.config, said("config"), "{case}");
            assert_eq!(found.state, said("state"), "{case}");
            assert_eq!(found.cache, said("cache"), "{case}");
        }
    }
}
