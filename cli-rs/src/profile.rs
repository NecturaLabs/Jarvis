//! Use the client profile only. Never look in the host or coding agents' folders.
use jarvis_contracts::{LIMITS, TEXTS};
use jarvis_local::ProfileDir;
use serde_json::json;
use std::time::{Duration, Instant};
use std::{
    env, fs,
    io::{self, Write},
    path::{Path, PathBuf},
};
use toml_edit::{DocumentMut, Item, Table, value};

use crate::{Reply, help::CONTRACT, storage::redacted};

const SCHEMA: i64 = LIMITS.at("settings").at("schema_version").whole() as i64;
const CONFIG: &str = "config.toml";
/// Settings only this client has. The host on the same PC refuses a `config.toml` with keys it
/// does not know, so an older one would stop starting.
const OWN: &str = "cli.toml";
#[derive(Clone)]
pub struct Profile {
    pub config: PathBuf,
    pub state: PathBuf,
    pub cache: PathBuf,
    pub settings: DocumentMut,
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
pub use jarvis_gateway::normalize_server_url as normalize;
impl Profile {
    pub fn open() -> Result<Self, String> {
        let home = env::home_dir().ok_or("No home directory")?;
        Self::open_with(&home, env::consts::OS, |key| {
            env::var_os(key).map(PathBuf::from)
        })
    }

    fn open_with(
        home: &Path,
        os: &str,
        lookup: impl Fn(&str) -> Option<PathBuf>,
    ) -> Result<Self, String> {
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
        let settings = load(&config)?;
        Ok(Self {
            config,
            state,
            cache,
            settings,
        })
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
        self.save_text(section, key, text)
            .map_err(|error| config_error(&self.config, &error))
    }

    fn save_text(&mut self, section: &str, key: &str, text: &str) -> Result<(), String> {
        let dir = ProfileDir::open(&self.config, true).map_err(|e| e.to_string())?;
        dir.restrict().map_err(|e| e.to_string())?;
        let _guard = config_lock(&dir)?;
        if (section, key) == ("chat", "number_format") {
            let mut own = read_own(&dir).unwrap_or_default();
            own[key] = value(text);
            dir.private(OWN, own.to_string().as_bytes())
                .map_err(|e| e.to_string())?;
            self.settings = with_numbers(std::mem::take(&mut self.settings), &dir);
            return Ok(());
        }
        // Read again while holding Python's lock. Other sessions may have edited the file.
        let (mut settings, _) = read_config(&dir)?;
        add_schema(&mut settings);
        let default = match (section, key) {
            ("client", "server_url") => "",
            ("client", "effort") => "high",
            ("chat", "time_format") => "12h",
            ("chat", "while_working") => "steer",
            _ => return Err("Unknown client setting".into()),
        };
        if !settings.contains_key(section) && text != default {
            settings[section] = Item::Table(Table::new());
        }
        if let Some(item) = settings.get_mut(section) {
            let table = item
                .as_table_like_mut()
                .ok_or("Invalid configuration section")?;
            if table.get(key).and_then(Item::as_str) != Some(text) {
                if text == default {
                    table.remove(key);
                } else if let Some(old) = table.get_mut(key).and_then(Item::as_value_mut) {
                    let decor = old.decor().clone();
                    *old = match old {
                        toml_edit::Value::String(s)
                            if s.display_repr().starts_with('\'') && !text.contains('\'') =>
                        {
                            format!("'{text}'")
                                .parse()
                                .map_err(|_| "Invalid setting value")?
                        }
                        _ => text.into(),
                    };
                    *old.decor_mut() = decor;
                } else {
                    table.insert(key, value(text));
                }
            }
        }
        let configured = validate(&settings)?;
        dir.private(CONFIG, settings.to_string().as_bytes())
            .map_err(|e| e.to_string())?;
        self.settings = with_numbers(runtime_settings(settings, configured), &dir);
        Ok(())
    }
    pub fn server_command(&mut self, url: Option<&str>, reset: bool) -> Result<Reply, String> {
        let message = match (url.filter(|s| !s.is_empty()), reset) {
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

impl Profile {
    pub fn text<'a>(&'a self, section: &str, key: &str, fallback: &'a str) -> &'a str {
        self.setting(section, key)
            .and_then(Item::as_str)
            .unwrap_or(fallback)
    }
    pub fn number(&self, section: &str, key: &str, default: usize) -> usize {
        self.setting(section, key)
            .and_then(Item::as_integer)
            .and_then(|v| v.try_into().ok())
            .unwrap_or(default)
    }
    pub fn seconds(&self, section: &str, key: &str, fallback: f64, min: f64, max: f64) -> Duration {
        let n = self
            .setting(section, key)
            .and_then(|v| v.as_float().or_else(|| v.as_integer().map(|x| x as f64)))
            .filter(|x| x.is_finite())
            .unwrap_or(fallback);
        Duration::from_secs_f64(n.clamp(min, max))
    }
    pub fn enabled(&self, section: &str, key: &str) -> bool {
        self.setting(section, key).and_then(Item::as_bool) == Some(true)
    }
    /// The apps in which callers may talk to Jarvis. None while that is off.
    pub fn callers_apps(&self) -> Vec<String> {
        if !self.enabled("pc_audio", "enabled") {
            return vec![];
        }
        let apps = self.setting("pc_audio", "apps").and_then(Item::as_array);
        let names = apps.into_iter().flatten();
        names
            .filter_map(|name| Some(name.as_str()?.trim().to_owned()))
            .filter(|name| !name.is_empty())
            .collect()
    }
    pub fn effort(&self) -> &str {
        self.text("client", "effort", "high")
    }
    pub fn vad_path(&self) -> PathBuf {
        self.cache.join("vad").join("silero_vad.onnx")
    }
    pub fn temp_dir(&self) -> PathBuf {
        let configured = self
            .setting("client", "temp_dir")
            .and_then(Item::as_str)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .filter(|p| p.is_absolute());
        configured
            .or_else(|| {
                env::var_os("JARVIS_TMPDIR")
                    .map(PathBuf::from)
                    .filter(|p| p.is_absolute())
            })
            .unwrap_or_else(env::temp_dir)
    }
}

/// The settings saved in this folder, or none when it does not exist yet.
pub(crate) fn load(config: &Path) -> Result<DocumentMut, String> {
    match ProfileDir::open(config, false) {
        Ok(dir) => read_config(&dir).map(|(settings, configured)| {
            with_numbers(runtime_settings(settings, configured), &dir)
        }),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(DocumentMut::new()),
        Err(error) => Err(error.to_string()),
    }
    .map_err(|error| config_error(config, &error))
}

// Normalize in memory only. A save edits a fresh document with the original formatting.
fn runtime_settings(mut settings: DocumentMut, configured: Option<String>) -> DocumentMut {
    if settings
        .get("client")
        .and_then(|client| client.get("server_url"))
        .is_some()
    {
        settings["client"]["server_url"] = value(configured.unwrap_or_default());
    }
    settings
}

fn read_own(dir: &ProfileDir) -> Option<DocumentMut> {
    let (bytes, _) = dir.read(OWN, 64 * 1024).ok()?;
    std::str::from_utf8(&bytes).ok()?.parse().ok()
}

/// Add this client's own setting in memory, beside the ones from `config.toml`.
fn with_numbers(mut settings: DocumentMut, dir: &ProfileDir) -> DocumentMut {
    const FORMATS: [&str; 3] = jarvis_contracts::CHOICES.at("number_format").names();
    let own = read_own(dir);
    if let Some(format) = own
        .as_ref()
        .and_then(|own| own.get("number_format")?.as_str())
        .filter(|s| FORMATS.contains(s))
    {
        if !settings.contains_key("chat") {
            settings["chat"] = Item::Table(Table::new());
        }
        if let Some(chat) = settings["chat"].as_table_like_mut() {
            chat.insert("number_format", value(format));
        }
    }
    settings
}

fn config_error(folder: &Path, message: &str) -> String {
    let path = redacted(&folder.join(CONFIG).to_string_lossy());
    format!("FAIL {path}: {message}")
}

fn config_lock(dir: &ProfileDir) -> Result<fs::File, String> {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        match dir.lock_file(".config.toml.lock") {
            Ok(file) => return Ok(file),
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                if Instant::now() >= deadline {
                    return Err("Configuration stayed locked for 5.0 s".into());
                }
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(e) => return Err(e.to_string()),
        }
    }
}

fn read_config(dir: &ProfileDir) -> Result<(DocumentMut, Option<String>), String> {
    let bytes = match dir.read(CONFIG, 32 * 1024 * 1024) {
        Ok((data, _)) => data,
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            return Ok((DocumentMut::new(), None));
        }
        Err(error) => return Err(error.to_string()),
    };
    let text = std::str::from_utf8(&bytes).map_err(|_| "Invalid UTF-8 in configuration")?;
    let settings = text
        .parse::<DocumentMut>()
        .map_err(|err| toml_diagnostic(text, &err))?;
    let configured = validate(&settings)?;
    Ok((settings, configured))
}

fn first_header(table: &mut Table) -> Option<&mut Table> {
    table.iter_mut().find_map(|(_, item)| match item {
        Item::Table(child) => {
            if child.is_implicit() || child.is_dotted() {
                first_header(child)
            } else {
                Some(child)
            }
        }
        Item::ArrayOfTables(tables) => tables.get_mut(0),
        _ => None,
    })
}

// Keep the file's opening comments ahead of the new root field, as tomlkit does.
fn add_schema(settings: &mut DocumentMut) {
    if settings.contains_key("schema_version") {
        return;
    }
    let prefix = if let Some(table) = first_header(settings.as_table_mut()) {
        let prefix = table.decor().prefix().cloned().unwrap_or_default();
        table.decor_mut().set_prefix("\n");
        prefix
    } else {
        let mut prefix = settings.trailing().as_str().unwrap_or_default().to_owned();
        if !prefix.is_empty() && !prefix.ends_with('\n') {
            prefix.push('\n');
        }
        settings.set_trailing("");
        prefix.into()
    };
    settings["schema_version"] = value(SCHEMA);
    settings
        .key_mut("schema_version")
        .unwrap()
        .leaf_decor_mut()
        .set_prefix(prefix);
}

fn toml_diagnostic(text: &str, error: &toml_edit::TomlError) -> String {
    // The default toml_edit Display includes a source line, which may contain private data.
    let kind = error.message().split(',').next().unwrap_or_default();
    let start = error.span().map_or(text.len(), |s| s.start);
    let reason = match kind {
        "unclosed table" => "Expected ']' at the end of a table declaration",
        "unclosed array table" => "Expected ']]' at the end of an array declaration",
        "key with no value" | "missing value for key" => {
            "Expected '=' after a key in a key/value pair"
        }
        "invalid key" | "invalid table" => "Invalid initial character for a key part",
        "unclosed array" => "Unclosed array",
        "invalid basic string" | "invalid literal string"
            if text.as_bytes().get(start) == Some(&b'\n') =>
        {
            r"Illegal character '\n'"
        }
        "invalid basic string" | "invalid literal string" if start == text.len() => {
            "Unterminated string"
        }
        _ => "Invalid value",
    };
    if start >= text.len() {
        return format!("{reason} (at end of document)");
    }
    let before = &text[..text.floor_char_boundary(start)];
    let line = before.bytes().filter(|&b| b == b'\n').count() + 1;
    let column = before
        .rsplit('\n')
        .next()
        .unwrap_or_default()
        .chars()
        .count()
        + 1;
    format!("{reason} (at line {line}, column {column})")
}

fn validation(field: &str, kind: &str, message: &str) -> String {
    let url = CONTRACT["validation_url"].as_str().unwrap();
    let field = redacted(field);
    format!(
        "1 validation error for Config\n{field}\n  {message} [type={kind}]\n    For further information visit {url}{kind}"
    )
}

fn validate(settings: &DocumentMut) -> Result<Option<String>, String> {
    if let Some(item) = settings.get("schema_version") {
        match item.as_integer() {
            Some(1..=SCHEMA) => {}
            Some(n) if n > SCHEMA => {
                const NEWER: &str = TEXTS.at("settings").at("newer").words();
                return Err(NEWER
                    .replace("{version}", &n.to_string())
                    .replace("{newest}", &SCHEMA.to_string()));
            }
            Some(n) => return Err(format!("schema_version {n} is not a version number")),
            None => return Err("schema_version is not a version number".into()),
        }
    }
    validate_keys(settings.as_table(), "", "config_fields")?;
    if let Some(value) = settings
        .get("chat")
        .and_then(|chat| chat.get("ask_timeout_s"))
    {
        let seconds = value
            .as_float()
            .or_else(|| value.as_integer().map(|n| n as f64));
        if !seconds.is_some_and(|n| (0.0..=86400.0).contains(&n)) {
            return Err("chat.ask_timeout_s must be a number between 0 and 86400".into());
        }
    }
    if let Some(boundaries) = settings.get("boundaries") {
        let boundaries = boundaries
            .as_table_like()
            .ok_or("Invalid boundaries table")?;
        if let Some(classes) = boundaries.get("classes") {
            let classes = classes.as_table_like().ok_or_else(|| {
                validation(
                    "boundaries.classes",
                    "dict_type",
                    "Input should be a valid dictionary",
                )
            })?;
            for (name, class) in classes.iter() {
                if !matches!(class.as_str(), Some("safe" | "deny")) {
                    return Err(validation(
                        &format!("boundaries.classes.{name}"),
                        "literal_error",
                        "Input should be 'safe' or 'deny'",
                    ));
                }
            }
        }
    }
    if let Some(calls) = settings.get("pc_audio") {
        let calls = calls.as_table_like().ok_or("Invalid pc_audio table")?;
        validate_keys(calls, "pc_audio.", "pc_audio_fields")?;
        if calls.get("enabled").is_some_and(|item| !item.is_bool()) {
            return Err(validation(
                "pc_audio.enabled",
                "bool_type",
                "Input should be a valid boolean",
            ));
        }
        let names = |item: &Item| {
            let list = item.as_array()?;
            list.iter()
                .all(|name| name.as_str().is_some_and(app_name))
                .then_some(())
        };
        if calls.get("apps").is_some_and(|item| names(item).is_none()) {
            return Err(validation(
                "pc_audio.apps",
                "value_error",
                "Value error, pc_audio.apps must be a list of app names, such as [\"discord\"]",
            ));
        }
    }
    let Some(client) = settings.get("client") else {
        return Ok(None);
    };
    let client = client.as_table_like().ok_or("Invalid client table")?;
    validate_keys(client, "client.", "client_fields")?;
    if let Some(effort) = client.get("effort")
        && !effort.as_str().is_some_and(jarvis_contracts::is_effort)
    {
        return Err(validation(
            "client.effort",
            "literal_error",
            "Input should be 'none', 'low', 'medium' or 'high'",
        ));
    }
    if client
        .get("background_checks")
        .is_some_and(|item| !item.is_bool())
    {
        return Err(validation(
            "client.background_checks",
            "bool_type",
            "Input should be a valid boolean",
        ));
    }
    if let Some(temp_dir) = client.get("temp_dir") {
        let raw_dir = temp_dir.as_str().ok_or_else(|| {
            validation(
                "client.temp_dir",
                "string_type",
                "Input should be a valid string",
            )
        })?;
        let trimmed = raw_dir.trim();
        if !trimmed.is_empty() && (trimmed.contains('\0') || !Path::new(trimmed).is_absolute()) {
            return Err(validation(
                "client.temp_dir",
                "value_error",
                "Value error, client.temp_dir must be an absolute path",
            ));
        }
    }
    let Some(raw) = client.get("server_url") else {
        return Ok(None);
    };
    let raw = raw.as_str().ok_or_else(|| {
        validation(
            "client.server_url",
            "string_type",
            "Input should be a valid string",
        )
    })?;
    if raw.trim().trim_end_matches('/').is_empty() {
        return Ok(None);
    }
    normalize(raw).map(Some).map_err(|error| {
        validation(
            "client.server_url",
            "value_error",
            &format!("Value error, {error}"),
        )
    })
}

fn app_name(name: &str) -> bool {
    !name.trim().is_empty() && name.len() <= 100 && !name.chars().any(char::is_control)
}

fn validate_keys(
    table: &dyn toml_edit::TableLike,
    prefix: &str,
    allowed: &str,
) -> Result<(), String> {
    let fields = CONTRACT[allowed].as_array().unwrap();
    for (key, _) in table.iter() {
        if !fields.iter().any(|field| field == key) {
            return Err(validation(
                &format!("{prefix}{key}"),
                "extra_forbidden",
                "Extra inputs are not permitted",
            ));
        }
    }
    Ok(())
}

#[cfg(test)]
mod parity_tests;
