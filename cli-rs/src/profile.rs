//! Use the client profile only. Never look in the host or coding agents' folders.
use serde_json::json;
use std::{
    env, fs,
    io::{self, Write},
    path::{Path, PathBuf},
};
use toml_edit::{DocumentMut, Item, Table, value};

use crate::Reply;
pub struct Profile {
    pub config: PathBuf,
    pub state: PathBuf,
    pub cache: PathBuf,
    pub settings: DocumentMut,
}
fn absolute(key: &str) -> Option<PathBuf> {
    env::var_os(key)
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
}
pub fn private_dir(path: &Path) -> io::Result<()> {
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.recursive(true).create(path)?;
    if !path.symlink_metadata()?.is_dir() {
        return Err(io::Error::other("Expected a private directory"));
    }
    Ok(())
}
pub fn atomic(path: &Path, bytes: &[u8]) -> io::Result<()> {
    let dir = path
        .parent()
        .ok_or_else(|| io::Error::other("Invalid file path"))?;
    private_dir(dir)?;
    let mut temp = tempfile::NamedTempFile::new_in(dir)?;
    temp.write_all(bytes)?;
    temp.as_file().sync_all()?;
    temp.persist(path)?;
    Ok(())
}
pub fn normalize(raw: &str) -> Result<String, String> {
    let invalid = || "Use the server's https:// address.".to_owned();
    let raw = raw.trim();
    let parsed = url::Url::parse(raw).map_err(|_| invalid())?;
    if raw.contains(['\n', '\r', '\\'])
        || !raw.contains("://")
        || raw.split_once("://").is_none_or(|(_, rest)| {
            rest.split('/')
                .next()
                .is_none_or(|h| h.is_empty() || h.contains('@'))
        })
        || parsed.fragment().is_some()
        || parsed.query().is_some()
        || parsed.host_str().is_none()
    {
        return Err(invalid());
    }
    if parsed.scheme() != "https"
        && !(parsed.scheme() == "http"
            && matches!(parsed.host_str(), Some("localhost" | "127.0.0.1" | "[::1]")))
    {
        return Err(
            "Use an https:// server address (plain http:// is allowed only for localhost).".into(),
        );
    }
    Ok(parsed.as_str().trim_end_matches('/').to_owned())
}
impl Profile {
    pub fn open() -> Result<Self, String> {
        let home = env::home_dir().ok_or("No home directory")?;
        let (config, state, cache) = if cfg!(windows) {
            let local = absolute("LOCALAPPDATA").unwrap_or_else(|| home.join("AppData/Local"));
            (
                absolute("APPDATA").unwrap_or_else(|| home.join("AppData/Roaming")),
                local.clone(),
                local,
            )
        } else if cfg!(target_os = "macos") {
            let support = home.join("Library/Application Support");
            (support.clone(), support, home.join("Library/Caches"))
        } else {
            (
                home.join(".config"),
                home.join(".local/state"),
                home.join(".cache"),
            )
        };
        let config = absolute("XDG_CONFIG_HOME").unwrap_or(config).join("jarvis");
        let state = absolute("XDG_STATE_HOME").unwrap_or(state).join("jarvis");
        let cache = absolute("XDG_CACHE_HOME")
            .map(|d| d.join("jarvis"))
            .unwrap_or_else(|| {
                if cfg!(windows) {
                    state.join("Cache")
                } else {
                    cache.join("jarvis")
                }
            });
        let file = config.join("config.toml");
        if file.is_symlink() {
            return Err("Refusing a linked configuration file".into());
        }
        let settings = match fs::read_to_string(file) {
            Ok(raw) => raw
                .parse::<DocumentMut>()
                .map_err(|_| "Invalid Jarvis configuration")?,
            Err(e) if e.kind() == io::ErrorKind::NotFound => DocumentMut::new(),
            Err(e) => return Err(e.to_string()),
        };
        if settings
            .get("schema_version")
            .is_some_and(|v| !matches!(v.as_integer(), Some(1..=4)))
        {
            return Err("Unsupported Jarvis configuration version".into());
        }
        let profile = Self {
            config,
            state,
            cache,
            settings,
        };
        if let Some(raw) = profile.configured() {
            normalize(raw)?;
        }
        Ok(profile)
    }
    pub fn setting(&self, section: &str, key: &str) -> Option<&Item> {
        self.settings.get(section)?.get(key)
    }
    pub fn configured(&self) -> Option<&str> {
        self.setting("client", "server_url")?
            .as_str()
            .filter(|s| !s.is_empty())
    }
    pub fn default_server() -> Option<&'static str> {
        option_env!("JARVIS_DEFAULT_SERVER_URL").filter(|s| !s.is_empty())
    }
    pub fn server(&self) -> (Option<&str>, &'static str) {
        if let Some(s) = self.configured() {
            (Some(s), "config")
        } else if let Some(s) = Self::default_server() {
            (Some(s), "default")
        } else {
            (None, "none")
        }
    }
    pub fn set_text(&mut self, section: &str, key: &str, text: &str) -> Result<(), String> {
        if !self.settings.contains_key(section) {
            self.settings[section] = Item::Table(Table::new());
        }
        let field = self.settings[section]
            .as_table_like_mut()
            .ok_or("Invalid configuration section")?;
        field.insert(key, value(text));
        atomic(
            &self.config.join("config.toml"),
            self.settings.to_string().as_bytes(),
        )
        .map_err(|e| e.to_string())
    }
    pub fn server_command(&mut self, url: Option<&str>, reset: bool) -> Result<Reply, String> {
        let message = match (url, reset) {
            (Some(_), true) => {
                return Ok(Reply::message(
                    2,
                    "FAIL pass either a server URL or --reset, not both",
                ));
            }
            (Some(raw), false) => {
                let url = match normalize(raw) {
                    Ok(v) => v,
                    Err(e) => return Ok(Reply::message(2, format!("FAIL {e}"))),
                };
                self.set_text("client", "server_url", &url)?;
                format!("ok   server set to {url}")
            }
            (None, true) => {
                self.set_text("client", "server_url", "")?;
                Self::default_server()
                    .map(|s| format!("ok   server reset to built-in default ({s})"))
                    .unwrap_or_else(|| {
                        "note Cleared custom server URL (no built-in default in this build).".into()
                    })
            }
            _ => match self.server() {
                (Some(url), "config") => format!("{url} (custom config)"),
                (Some(url), _) => format!("{url} (built-in default)"),
                _ => "note No backend server configured. Set one with `jarvis server <HTTPS URL>`."
                    .into(),
            },
        };
        let (server, source) = self.server();
        Ok(Reply::fields(
            0,
            message,
            json!({"server":server,"source":source,"configured":self.configured(),"default":Self::default_server()}),
        ))
    }
}
