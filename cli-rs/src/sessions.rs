//! Terminal metadata and private conversation snapshots have independent lifetimes.
use crate::{Profile, storage};
use anyhow::{Context, Result, bail, ensure};
use jarvis_local::ProfileDir;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::VecDeque,
    fs, io,
    path::{Path, PathBuf},
    time::{Duration, Instant, SystemTime},
};
use uuid::Uuid;

pub fn message_chars(items: &[Value]) -> usize {
    items
        .iter()
        .map(|v| {
            let text = if let Some(parts) = v["content"].as_array() {
                parts
                    .iter()
                    .map(|part| match part["type"].as_str() {
                        Some("image_url") => 3 * 1024, // vision tokens, independent of transport encoding
                        _ => part["text"].as_str().map_or(0, |s| s.chars().count()),
                    })
                    .sum()
            } else {
                v["content"].as_str().map_or(0, |s| s.chars().count())
            };
            let calls = v
                .get("tool_calls")
                .map_or(0, |c| c.to_string().chars().count());
            let thought = v["reasoning_content"]
                .as_str()
                .map_or(0, |s| s.chars().count());
            (text + thought + calls).div_ceil(3) * 3 + 24
        })
        .sum()
}

fn escaped_prefix(mut text: &str, room: usize) -> String {
    take_escaped(&mut text, room)
}

pub fn take_escaped(text: &mut &str, mut room: usize) -> String {
    let mut end = 0;
    for ch in text.chars() {
        let size = if matches!(ch, '<' | '>') { 4 } else { 1 };
        if room < size {
            break;
        }
        room -= size;
        end += ch.len_utf8();
    }
    let (prefix, rest) = text.split_at(end);
    *text = rest;
    crate::agent::inert(prefix)
}

pub fn digest(input: &str) -> String {
    format!("{:x}", Sha256::digest(input.as_bytes()))
}
pub fn now() -> f64 {
    jiff::Timestamp::now().as_millisecond() as f64 / 1000.
}
pub fn id() -> String {
    Uuid::new_v4().simple().to_string()
}
pub fn scoped_id(id: &str) -> bool {
    (8..=32).contains(&id.len())
        && id
            .bytes()
            .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
}
pub fn folder_id(folder: &Path) -> Result<String> {
    Ok(jarvis_local::project_id(folder)?)
}
fn account(p: &Profile) -> Result<String> {
    jarvis_gateway::saved_account(&p.state).map_err(anyhow::Error::msg)
}

// Validate the open descriptor. Only the old prompt_toolkit file may be
// readable by others, and its first update replaces it with a private file.
fn read_file(path: &Path, history: bool, limit: u64) -> Result<String> {
    let dir = ProfileDir::open(path.parent().context("Missing state directory")?, false)?;
    let name = path
        .file_name()
        .and_then(|v| v.to_str())
        .context("Invalid state file")?;
    let (bytes, info) = dir.read(name, limit as usize)?;
    let forbidden = if history { 0o022 } else { 0o077 };
    ensure!(info.mode & forbidden == 0, "Unsafe session file");
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let meta = path.symlink_metadata()?;
        ensure!(
            meta.uid() == rustix::process::geteuid().as_raw()
                && info.id == (meta.dev(), meta.ino()),
            "Unsafe session file"
        );
    }
    Ok(String::from_utf8(bytes)?)
}

// Match Python's exclusive session lock. Only the short-lived profile lock
// waits for peers. A second open of the same editor lease must fail at once.
fn session_lock(p: &Profile) -> Result<fs::File> {
    let deadline = Instant::now() + Duration::from_secs(2);
    #[cfg(unix)]
    let dir = ProfileDir::open(&p.state, true)?;
    loop {
        #[cfg(unix)]
        let lock = dir.lock_file("sessions.lock").map_err(anyhow::Error::from);
        #[cfg(windows)]
        let lock = storage::lock(&p.state.join("sessions.lock"));
        match lock {
            Err(e)
                if e.downcast_ref::<io::Error>().is_some_and(|v| {
                    matches!(
                        v.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::AlreadyExists
                    )
                }) && Instant::now() < deadline =>
            {
                std::thread::sleep(Duration::from_millis(10));
            }
            Ok(guard) => {
                let root = p.state.join("sessions");
                recover_pending(&root, false)?;
                recover_pending(&root.join("editor"), true)?;
                return Ok(guard);
            }
            result => return result,
        }
    }
}

// The session lock serializes publication. If the process died after renaming
// the conversation, finish publishing exactly the metadata for that revision.
fn recover_pending(root: &Path, editor: bool) -> Result<()> {
    let path = root.join(".pending");
    if !path.try_exists()? {
        return Ok(());
    }
    let directory = ProfileDir::open(root, false)?;
    let pending = read_json(&path)?;
    let sid = pending["session"]
        .as_str()
        .context("Invalid pending session")?;
    let key = if editor {
        editor_id(sid).context("Invalid editor session")?
    } else {
        ensure!(scoped_id(sid), "Invalid pending session");
        sid
    };
    let file = root.join(format!("{key}.conv.json"));
    if file.try_exists()?
        && pending["revision"].as_str().is_some_and(scoped_id)
        && read_json(&file)?["revision"] == pending["revision"]
        && pending["metadata"].is_object()
    {
        directory.private(
            &format!("{sid}.json"),
            &serde_json::to_vec(&pending["metadata"])?,
        )?;
    }
    directory.remove(".pending")?;
    directory.sync()?;
    Ok(())
}

/// Written files named beside a summary. A short list let the model invent the rest.
pub(crate) const MAX_FILES: usize = 40;
const SNAPSHOT_BYTES: usize = 32 * 1024 * 1024;

fn read_json(path: &Path) -> Result<Value> {
    Ok(serde_json::from_str(&read_file(
        path,
        false,
        if path.to_string_lossy().ends_with(".conv.json") {
            // Older clients could publish snapshots larger than their own read limit.
            (SNAPSHOT_BYTES * 8) as u64
        } else {
            SNAPSHOT_BYTES as u64
        },
    )?)?)
}

const INPUT_LIMIT: usize = 200;
const OWNER_PREFIX: &str = "# jarvis-owner ";

fn eligible_input(text: &str) -> bool {
    static SENSITIVE: std::sync::LazyLock<regex::Regex> = std::sync::LazyLock::new(|| {
        regex::Regex::new(concat!(
        r"(?i:\b(?:\w*token|api[_-]?key|password|secret)\s*[:=]|\bbearer\s+\S+|data:(?:image|video)/)",
        r"|\[Image #|\[Video #|\[Pasted text #|\[redacted\]|[\u202a-\u202e\u2066-\u2069]"
    )).unwrap()
    });
    !text.trim().is_empty()
        && text.chars().nth(500).is_none()
        && text.lines().nth(5).is_none()
        && !jarvis_local::credential_input(text)
        && !SENSITIVE.is_match(text)
        && storage::redacted(text) == text
}

// prompt_toolkit groups consecutive '+' lines into one entry. Its ignored
// comment line carries the grant digest for new entries, or a legacy date.
fn read_history(path: &Path) -> Result<VecDeque<(String, String)>> {
    let mut entries = VecDeque::new();
    if !path.try_exists()? && !path.is_symlink() {
        return Ok(entries);
    }
    let data = read_file(path, true, 8 * 1024 * 1024)?;
    let mut lines = data.lines().peekable();
    let mut header = "";
    while let Some(line) = lines.next() {
        let Some(first) = line.strip_prefix('+') else {
            header = line;
            continue;
        };
        let mut text = first.to_owned();
        while let Some(next) = lines.next_if(|v| v.starts_with('+')) {
            text.push('\n');
            text.push_str(&next[1..]);
        }
        if eligible_input(&text) {
            if entries.len() == INPUT_LIMIT {
                entries.pop_front();
            }
            entries.push_back((header.to_owned(), text));
        }
    }
    Ok(entries)
}

pub fn input_history(p: &Profile) -> Vec<String> {
    let Ok(owner) = account(p) else {
        return vec![];
    };
    let Ok(entries) = read_history(&p.state.join("tui-history")) else {
        return vec![];
    };
    entries
        .into_iter()
        .filter(|(header, _)| {
            header
                .strip_prefix(OWNER_PREFIX)
                .is_none_or(|scope| scope == owner)
        })
        .map(|(_, text)| text)
        .collect()
}

pub fn save_input(p: &Profile, text: &str) -> Result<()> {
    if !eligible_input(text) {
        return Ok(());
    }
    let owner = account(p)?;
    let _guard = session_lock(p)?;
    let path = p.state.join("tui-history");
    let mut entries = read_history(&path)?;
    if entries.len() == INPUT_LIMIT {
        entries.pop_front();
    }
    entries.push_back((format!("{OWNER_PREFIX}{owner}"), text.to_owned()));
    let mut data = String::new();
    for (header, entry) in entries {
        data.push('\n');
        data.push_str(&header);
        data.push('\n');
        for line in entry.split('\n') {
            data.push('+');
            data.push_str(line);
            data.push('\n');
        }
    }
    ensure!(account(p)? == owner, "Session sign-in changed");
    ProfileDir::open(&p.state, false)?.private("tui-history", data.as_bytes())?;
    Ok(())
}

fn generation(dir: &Path) -> Result<String> {
    let directory = ProfileDir::open(dir, true)?;
    directory.restrict()?;
    let path = dir.join(".generation");
    if !path.try_exists()? && !path.is_symlink() {
        directory.private(".generation", id().as_bytes())?;
    }
    let marker = read_file(&path, false, 64)?;
    ensure!(
        marker.len() == 32 && scoped_id(&marker),
        "Invalid generation"
    );
    Ok(marker)
}

fn terminal_meta(
    path: &Path,
    sid: &str,
    folder: &Path,
    owner: &str,
    project: &str,
) -> Result<Value> {
    let mut data = read_json(path)?;
    ensure!(
        data["cwd"].as_str().map(Path::new) == Some(folder)
            && data.get("session_id").is_none_or(|v| v == sid)
            && data.get("owner").is_none_or(|v| v == owner)
            && data.get("project").is_none_or(|v| v == project),
        "Session unavailable"
    );
    // The Python CLI derived these fields when reading older session records.
    data["session_id"] = json!(sid);
    if data["updated_at"].is_null() {
        data["updated_at"] = json!(
            path.symlink_metadata()?
                .modified()?
                .duration_since(SystemTime::UNIX_EPOCH)?
                .as_secs_f64()
        );
    }
    ensure!(data["updated_at"].is_number(), "Invalid session time");
    if data.get("title").is_none() {
        data["title"] = json!(
            storage::redacted(data["preview"].as_str().unwrap_or_default())
                .chars()
                .take(40)
                .collect::<String>()
        );
    }
    if !data["timings"].is_object() {
        data["timings"] = json!({});
    }
    Ok(data)
}

pub fn list(p: &Profile, folder: &Path) -> Result<Vec<Value>> {
    let root = p.state.join("sessions");
    if !root.try_exists()? {
        return Ok(vec![]);
    }
    ensure!(root.symlink_metadata()?.is_dir(), "Invalid session folder");
    let owner = account(p)?;
    let project = folder_id(folder)?;
    let mut entries = vec![];
    for item in fs::read_dir(&root)? {
        let path = item?.path();
        if let Some(sid) = path
            .file_name()
            .and_then(|s| s.to_str())
            .and_then(|s| s.strip_suffix(".json"))
            .filter(|s| scoped_id(s))
            && let Ok(data) = terminal_meta(&path, sid, folder, &owner, &project)
        {
            entries.push(data);
        }
    }
    ensure!(account(p)? == owner, "Session sign-in changed");
    entries.sort_by(|a, b| {
        b["updated_at"]
            .as_f64()
            .unwrap_or_default()
            .total_cmp(&a["updated_at"].as_f64().unwrap_or_default())
    });
    Ok(entries)
}
pub fn resume_labels(rows: &[Value], clock: &str, numbers: &str) -> Vec<String> {
    let format = if clock == "24h" {
        "%Y-%m-%d %H:%M"
    } else {
        "%Y-%m-%d %-I:%M %p"
    };
    let mut prefixes = std::collections::HashMap::new();
    // list() returns scoped hexadecimal IDs of at least eight characters.
    for id in rows.iter().filter_map(|row| row["session_id"].as_str()) {
        *prefixes.entry(&id[..8]).or_insert(0) += 1;
    }
    rows.iter()
        .map(|row| {
            let id = row["session_id"].as_str().expect("validated session ID");
            let short = if prefixes[&id[..8]] == 1 {
                &id[..8]
            } else {
                id
            };
            let title: String = storage::redacted(row["title"].as_str().unwrap_or_default())
                .chars()
                .filter(|c| !matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'))
                .take(40)
                .collect();
            let title = title.split_whitespace().collect::<Vec<_>>().join(" ");
            let activity = row["updated_at"]
                .as_f64()
                .and_then(|s| jiff::Timestamp::from_second(s.floor() as i64).ok())
                .map(|ts| {
                    ts.to_zoned_datetime(jiff::tz::TimeZone::system())
                        .strftime(format)
                        .to_string()
                })
                .unwrap_or_else(|| "Time unavailable".into());
            let size = row["context_tokens"]
                .as_u64()
                .map(|n| {
                    format!(
                        "Conversation {} tokens",
                        jarvis_terminal::figures(&jarvis_terminal::grouped(n), numbers)
                    )
                })
                .unwrap_or_else(|| "Conversation size unknown".into());
            if title.is_empty() {
                format!("{activity} · #{short} · {size}")
            } else {
                format!("{title} · #{short} · {activity} · {size}")
            }
        })
        .collect()
}

pub fn resolve(p: &Profile, folder: &Path, prefix: &str) -> Result<String> {
    let prefix = prefix.trim().to_ascii_lowercase();
    ensure!(
        !prefix.is_empty() && prefix.len() <= 32 && prefix.bytes().all(|b| b.is_ascii_hexdigit()),
        "Invalid session id"
    );
    let mut found = None;
    let mut ambiguous = false;
    for entry in list(p, folder)? {
        if let Some(s) = entry["session_id"]
            .as_str()
            .filter(|s| s.starts_with(&prefix))
        {
            if s == prefix {
                return Ok(s.to_owned());
            }
            ambiguous |= found.is_some();
            found = Some(s.to_owned());
        }
    }
    ensure!(!ambiguous, "Ambiguous session prefix");
    found.context("No session with this ID in the project")
}
fn editor_id(name: &str) -> Option<&str> {
    name.strip_prefix("jarvis-")
        .filter(|s| s.len() == 32 && scoped_id(s))
}

fn editor_meta(path: &Path) -> Result<Value> {
    let mut meta = read_json(path)?;
    ensure!(
        meta.get("version").is_none_or(|v| v == 1)
            && meta["owner"].is_string()
            && meta["project"].is_string()
            && meta["trusted"].is_boolean()
            && matches!(
                meta["effort"].as_str(),
                Some("low" | "medium" | "none" | "high")
            )
            && meta
                .get("mode")
                .is_none_or(|v| matches!(v.as_str(), Some("coding" | "planning"))),
        "Invalid editor metadata"
    );
    meta["version"] = json!(1);
    Ok(meta)
}

fn editor_lease(path: &Path) -> Result<fs::File> {
    #[cfg(unix)]
    {
        let dir = ProfileDir::open(path.parent().context("Missing state directory")?, false)?;
        Ok(dir.lock_file(
            path.file_name()
                .and_then(|n| n.to_str())
                .context("Invalid lock")?,
        )?)
    }
    #[cfg(windows)]
    {
        storage::lock(path)
    }
}

fn prune_editor(dir: &Path, days: usize, keep: usize) -> Result<()> {
    let cutoff = if days == 0 {
        None
    } else {
        SystemTime::now().checked_sub(Duration::from_secs((days as u64).saturating_mul(86400)))
    };
    let directory = ProfileDir::open(dir, false)?;
    let mut entries = vec![];
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let name = entry.file_name();
        if let Some(sid) = name
            .to_str()
            .and_then(|s| s.strip_suffix(".json"))
            .and_then(editor_id)
            && entry.file_type()?.is_file()
        {
            entries.push((entry.metadata()?.modified()?, sid.to_owned()));
        }
    }
    entries.sort_unstable_by(|a, b| b.cmp(a));
    for (index, (stamp, sid)) in entries.into_iter().enumerate() {
        if index < keep && cutoff.is_none_or(|cut| stamp >= cut) {
            continue;
        }
        let meta = dir.join(format!("jarvis-{sid}.json"));
        let path = meta.with_extension("lock");
        let Ok(_lease) = editor_lease(&path) else {
            continue;
        };
        let conversation = dir.join(format!("{sid}.conv.json"));
        // Only expire recognized records, never follow a filename from JSON.
        if meta.symlink_metadata()?.modified()? != stamp || editor_meta(&meta).is_err() {
            continue;
        }
        if conversation.try_exists()? {
            if !read_json(&conversation)
                .is_ok_and(|v| v.get("version").is_none_or(|n| n == 1) && v["turns"].is_array())
            {
                continue;
            }
            directory.remove(&format!("{sid}.conv.json"))?;
        }
        directory.remove(&format!("jarvis-{sid}.json"))?;
        #[cfg(unix)]
        directory.remove(&format!("jarvis-{sid}.lock"))?;
    }
    Ok(())
}

pub struct Conversation {
    pub sid: String,
    pub meta: Value,
    pub data: Value,
    root: Option<PathBuf>,
    editor: bool,
    folder: PathBuf,
    generation: Option<String>,
    old: Option<String>,
    lease: Option<fs::File>,
}
impl Conversation {
    pub fn new(folder: &Path, effort: &str) -> Self {
        let sid = id()[..12].to_owned();
        let data = json!({"version":1,"summary":"","summary_outside":false,"summary_private":false,"summary_upto":0,"plan":[],"touched":[],"saved_at":0.0,"revision":"","turns":[],"views":{},"budgets":{},"session":"","era":""});
        let meta = json!({"session_id":sid,"cwd":folder,"updated_at":now(),"effort":effort,"preview":"","title":"","timings":{},"turns":0,"context_tokens":0});
        Self {
            sid,
            meta,
            data,
            root: None,
            editor: false,
            folder: folder.to_owned(),
            generation: None,
            old: None,
            lease: None,
        }
    }
    fn path(&self, directory: &Path) -> PathBuf {
        directory.join(format!(
            "{}.conv.json",
            self.sid.trim_start_matches("jarvis-")
        ))
    }
    pub fn terminal(
        p: &Profile,
        folder: &Path,
        effort: &str,
        resume: Option<&str>,
    ) -> Result<Self> {
        let mut c = Self::new(folder, effort);
        let owner = account(p)?;
        let project = folder_id(folder)?;
        let root = p.state.join("sessions");
        let _guard = session_lock(p)?;
        c.generation = Some(generation(&root)?);
        if let Some(prefix) = resume {
            c.sid = resolve(p, folder, prefix)?;
            c.meta = terminal_meta(
                &root.join(format!("{}.json", c.sid)),
                &c.sid,
                folder,
                &owner,
                &project,
            )?;
            c.load(&root)?;
        }
        c.meta["owner"] = json!(owner);
        c.meta["project"] = json!(project);
        c.root = Some(root);
        ensure!(c.current_owner(p) && c.retained(), "Session unavailable");
        Ok(c)
    }

    fn load(&mut self, directory: &Path) -> Result<()> {
        let mut value = read_json(&self.path(directory))?;
        ensure!(
            value.get("version").is_none_or(|v| v == 1) && value["turns"].is_array(),
            "Unsupported conversation format"
        );
        self.old = Some(digest(&value.to_string()));
        value["version"] = json!(1);
        self.data = value;
        Ok(())
    }
    pub fn editor(
        p: &Profile,
        folder: &Path,
        effort: &str,
        sid: Option<&str>,
        scope: &str,
        trusted: bool,
    ) -> Result<Self> {
        let canonical = storage::canonical(folder)?;
        let folder = canonical.as_path();
        let mut c = Self::new(folder, effort);
        c.editor = true;
        let name = sid
            .map(str::to_owned)
            .unwrap_or_else(|| format!("jarvis-{}", id()));
        ensure!(editor_id(&name).is_some(), "Invalid editor session");
        c.sid = name;
        let project = folder_id(folder)?;
        c.meta = json!({
            "version": 1,
            "owner": scope,
            "project": project,
            "trusted": trusted,
            "effort": effort,
            "mode": "coding",
        });
        let dir = p.state.join("sessions").join("editor");
        let _lock = session_lock(p)?;
        ensure!(c.current_owner(p), "Editor session scope changed");
        ProfileDir::open(&p.state.join("sessions"), true)?.restrict()?;
        c.generation = Some(generation(&dir)?);
        c.root = Some(dir.clone());
        let keep = if p.number("chat", "archive_keep", 50) == 0 {
            0
        } else {
            200
        };
        let days = p.number("privacy", "keep_days", 30);
        prune_editor(&dir, days, keep)?;
        if keep == 0 {
            ensure!(sid.is_none(), "Session history disabled");
            return Ok(c);
        }
        let path = dir.join(format!("{}.json", c.sid));
        if sid.is_some() {
            ensure!(path.is_file(), "Session unavailable");
        }
        c.lease = Some(editor_lease(&path.with_extension("lock"))?);
        if sid.is_some() {
            let meta = editor_meta(&path)?;
            for k in ["owner", "trusted", "project"] {
                ensure!(meta[k] == c.meta[k], "Editor session scope changed");
            }
            c.meta = meta;
            c.load(&dir)?;
        } else {
            c.persist(p)?;
            prune_editor(&dir, days, keep)?;
        }
        ensure!(c.current_owner(p) && c.retained(), "Session unavailable");
        Ok(c)
    }

    pub fn current_owner(&self, p: &Profile) -> bool {
        if self.meta.get("owner").is_none() {
            return self.root.is_none() && !self.editor;
        }
        account(p).is_ok_and(|v| self.meta["owner"] == v)
            && folder_id(&self.folder).is_ok_and(|v| self.meta["project"] == v)
            && (!self.editor
                || storage::trusted(p).is_ok_and(|paths| {
                    self.meta["trusted"] == paths.contains(self.folder.to_string_lossy().as_ref())
                }))
    }

    #[cfg(target_os = "linux")]
    pub fn job_guard(&self, p: Profile) -> std::sync::Arc<dyn Fn() -> bool + Send + Sync> {
        // No history, access token or file lease travels with a check.
        let binding = Self {
            sid: self.sid.clone(),
            root: self.root.clone(),
            folder: self.folder.clone(),
            generation: self.generation.clone(),
            old: self.old.as_ref().map(|_| String::new()),
            meta: json!({"owner":self.meta["owner"],"project":self.meta["project"]}),
            data: Value::Null,
            editor: false,
            lease: None,
        };
        std::sync::Arc::new(move || {
            binding.retained()
                && binding.current_owner(&p)
                && binding.meta["owner"]
                    .as_str()
                    .is_some_and(|id| jarvis_gateway::grant_current(&p.state, id))
        })
    }
    pub fn retained(&self) -> bool {
        let Some(root) = self.root.as_deref() else {
            return true;
        };
        if root.is_symlink() || root.parent().is_none_or(Path::is_symlink) {
            return false;
        }
        if let Some(expected) = &self.generation
            && read_file(&root.join(".generation"), false, 64)
                .ok()
                .as_ref()
                != Some(expected)
        {
            return false;
        }
        self.old.is_none()
            || root
                .join(format!("{}.json", self.sid))
                .symlink_metadata()
                .is_ok_and(|m| m.is_file())
    }
    pub fn media_dir(&self) -> Option<PathBuf> {
        let path = self.root.as_ref()?.join(&self.sid).join("media");
        if self.editor || !scoped_id(&self.sid) {
            return None;
        }
        ProfileDir::open(&path, false).ok().map(|_| path)
    }

    pub fn compact_lease(&self) -> Result<Option<fs::File>> {
        let Some(root) = &self.root else {
            return Ok(None);
        };
        let guard =
            editor_lease(&root.join(format!("{}.compact.lock", self.sid))).map_err(|e| {
                if e.downcast_ref::<io::Error>().is_some_and(|v| {
                    matches!(
                        v.kind(),
                        io::ErrorKind::WouldBlock | io::ErrorKind::AlreadyExists
                    )
                }) {
                    e.context("Compaction is already running for this session")
                } else {
                    e
                }
            })?;
        self.verify_revision()?;
        Ok(Some(guard))
    }

    // Called with the session's compact lease held. Check whether an identical
    // compaction attempt already failed or failed to save space.
    pub fn check_compaction_claim(&self, p: &Profile, input: &str) -> Result<bool> {
        let Some(root) = &self.root else {
            return Ok(true);
        };
        let _guard = session_lock(p)?;
        ensure!(
            self.retained() && self.current_owner(p),
            "Session unavailable"
        );
        self.verify_revision()?;
        let name = format!("{}.compact-attempt", self.sid);
        let key = digest(input);
        Ok(!(root.join(&name).try_exists()? && read_file(&root.join(&name), false, 64)? == key))
    }

    // Called with the session's compact lease held when an attempt fails after
    // retry or saves too little space, preventing immediate repeat loops.
    pub fn record_compaction_attempt(&self, p: &Profile, input: &str) -> Result<()> {
        let Some(root) = &self.root else {
            return Ok(());
        };
        let _guard = session_lock(p)?;
        if !self.retained() || !self.current_owner(p) || self.verify_revision().is_err() {
            return Ok(());
        }
        let name = format!("{}.compact-attempt", self.sid);
        let key = digest(input);
        ProfileDir::open(root, false)?.private(&name, key.as_bytes())?;
        Ok(())
    }

    pub fn verify_revision(&self) -> Result<()> {
        if let (Some(root), Some(old)) = (&self.root, &self.old) {
            ensure!(
                digest(&read_json(&self.path(root))?.to_string()) == *old,
                "Session changed. Resume it before continuing."
            );
        }
        Ok(())
    }

    pub fn backup_for_compaction(&self, p: &Profile) -> Result<()> {
        if let Some(root) = &self.root {
            let _guard = session_lock(p)?;
            ensure!(
                self.retained() && self.current_owner(p),
                "Session unavailable"
            );
            self.verify_revision()?;
            let directory = ProfileDir::open(root, false)?;
            directory.private(
                &format!("{}.before-compact", self.sid),
                &serde_json::to_vec(&self.data)?,
            )?;
        }
        Ok(())
    }

    pub fn save_turn(&mut self, p: &Profile, media: &[jarvis_media::Original]) -> Result<()> {
        let old = self.old.clone();
        let result = if media.is_empty() {
            self.save(p)
        } else {
            self.save_attachments(p, media)
                .context("Could not save the attached media with this conversation")
        };
        if result.is_err() && self.old == old {
            self.data["turns"].as_array_mut().unwrap().pop();
        }
        result
    }

    fn save_attachments(&mut self, p: &Profile, media: &[jarvis_media::Original]) -> Result<()> {
        let _guard = session_lock(p)?;
        ensure!(
            !self.editor && scoped_id(&self.sid) && self.current_owner(p) && self.retained(),
            "Session unavailable"
        );
        let root = self.root.as_ref().context("Missing session directory")?;
        let path = root.join(&self.sid).join("media");
        let directory = ProfileDir::open(&path, true)?;
        directory.restrict()?;
        let turn = self.data["turns"]
            .as_array_mut()
            .and_then(|t| t.last_mut())
            .context("Missing turn")?;
        let uid = turn["uid"]
            .as_str()
            .filter(|s| s.len() == 16 && scoped_id(s))
            .context("Invalid turn")?;
        let mut staged = Vec::new();
        let mut lines = Vec::new();
        for (index, original) in media.iter().enumerate() {
            let number = index + 1;
            let name = format!("{uid}-{number}.{}", original.extension());
            lines.push(format!(
                "{} {number}: sessions/{}/media/{name}",
                original.kind(),
                self.sid
            ));
            staged.push((name, directory.stage(original.bytes(), 0o600, || Ok(()))?));
        }
        let note = lines.join("\n");
        turn["request"] =
            json!(format!("{}\n{note}", turn["request"].as_str().unwrap_or("")).trim_start());
        turn["media"] = json!(note);
        let mut published = Vec::new();
        let old = self.old.clone();
        let saved = (|| -> Result<()> {
            for (name, file) in staged {
                file.publish(&name, false)?;
                let identity = directory.metadata(&name)?.id;
                published.push((name, identity));
            }
            directory.sync()?;
            self.persist(p)
        })();
        if saved.is_err() && self.old == old {
            for (name, identity) in published {
                if directory
                    .metadata(&name)
                    .is_ok_and(|info| info.id == identity)
                {
                    directory.remove(&name)?;
                }
            }
        }
        saved
    }

    pub fn save(&mut self, p: &Profile) -> Result<()> {
        if self.root.is_none() {
            return Ok(());
        }
        let _guard = session_lock(p)?;
        self.persist(p)
    }
    fn persist(&mut self, p: &Profile) -> Result<()> {
        let previous = (self.data.clone(), self.meta.clone(), self.old.clone());
        let result = self.publish(p);
        if result.is_err() && previous.2 == self.old {
            self.data = previous.0;
            self.meta = previous.1;
        }
        result
    }

    fn publish(&mut self, p: &Profile) -> Result<()> {
        let Some(root) = &self.root else {
            return Ok(());
        };
        ensure!(
            self.current_owner(p) && self.retained(),
            "This conversation is unavailable"
        );
        if self.editor && self.lease.is_none() {
            return Ok(());
        }
        let metadata = root.join(format!("{}.json", self.sid));
        let file = self.path(root);
        if let Some(old) = &self.old {
            let saved = read_json(&metadata)?;
            if self.editor {
                ensure!(
                    ["owner", "trusted", "project"]
                        .iter()
                        .all(|&k| saved[k] == self.meta[k]),
                    "Editor session scope changed"
                );
            } else {
                ensure!(
                    saved["cwd"] == self.meta["cwd"]
                        && ["owner", "project", "session_id"]
                            .iter()
                            .all(|&k| saved.get(k).is_none_or(|v| v == &self.meta[k])),
                    "Session scope changed"
                );
            }
            let content = read_json(&file)?;
            ensure!(
                digest(&content.to_string()) == *old,
                "Another process changed this conversation"
            );
        } else if file.try_exists()?
            || metadata.try_exists()?
            || metadata.is_symlink()
            || file.is_symlink()
        {
            bail!("Session identifier is already in use");
        }
        self.data["saved_at"] = json!(now());
        self.data["revision"] = json!(id());
        if !self.editor {
            self.meta["updated_at"] = json!(now());
            self.meta["turns"] = json!(self.turns().len());
            self.meta["context_tokens"] = json!(self.token_estimate());
            if self.meta["preview"].as_str().unwrap_or("").is_empty() {
                self.meta["preview"] = json!(
                    self.turns()
                        .first()
                        .and_then(|t| t["request"].as_str())
                        .unwrap_or("")
                        .chars()
                        .take(72)
                        .collect::<String>()
                );
            }
        }
        let mut bytes = serde_json::to_vec(&self.data)?;
        if bytes.len() > SNAPSHOT_BYTES {
            let mut reduced = self.data.clone();
            let mut remaining = bytes.len();
            for turn in reduced["turns"].as_array_mut().unwrap() {
                if remaining <= SNAPSHOT_BYTES {
                    break;
                }
                if let Some(work) = turn.get_mut("work").filter(|v| v.is_array()) {
                    remaining -= serde_json::to_vec(work)?.len() - 2;
                    *work = json!([]);
                }
            }
            if remaining > SNAPSHOT_BYTES {
                let mut boundary = reduced["summary_upto"]
                    .as_u64()
                    .unwrap_or(0)
                    .min(reduced["turns"].as_array().map_or(0, Vec::len) as u64)
                    as usize;
                let turns = reduced["turns"].as_array_mut().unwrap();
                let mut drop = 0;
                while drop < boundary && remaining > SNAPSHOT_BYTES {
                    remaining =
                        remaining.saturating_sub(serde_json::to_vec(&turns[drop])?.len() + 1);
                    drop += 1;
                }
                if drop > 0 {
                    turns.drain(..drop);
                    boundary -= drop;
                    reduced["summary_upto"] = json!(boundary);
                }
            }
            ensure!(
                remaining <= SNAPSHOT_BYTES,
                "Conversation too large to save. Use /compact first."
            );
            self.data = reduced;
            bytes = serde_json::to_vec(&self.data)?;
            if !self.editor {
                self.meta["turns"] = json!(self.turns().len());
            }
            self.meta["context_tokens"] = json!(self.token_estimate());
        }
        let directory = ProfileDir::open(root, false)?;
        // Stage both files before publishing either. The conversation is the commit point.
        let name = file
            .file_name()
            .and_then(|n| n.to_str())
            .context("Invalid session file")?;
        let meta_name = format!("{}.json", self.sid);
        for target in [name, meta_name.as_str()] {
            match directory.metadata(target) {
                Ok(meta) => ensure!(meta.regular && meta.single, "Invalid session file"),
                Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                Err(e) => return Err(e.into()),
            }
        }
        let snapshot = directory.stage(&bytes, 0o600, || Ok(()))?;
        let pending = serde_json::to_vec(
            &json!({"session":self.sid,"revision":self.data["revision"],"metadata":self.meta}),
        )?;
        ensure!(
            pending.len() <= SNAPSHOT_BYTES,
            "Session metadata too large"
        );
        let staged = directory.stage(&serde_json::to_vec(&self.meta)?, 0o600, || Ok(()))?;
        directory.private(".pending", &pending)?;
        snapshot.publish(name, true)?;
        self.old = Some(digest(&self.data.to_string()));
        directory.sync()?;
        if staged.publish(&meta_name, true).is_err() {
            return recover_pending(root, self.editor);
        }
        directory.sync()?;
        directory.remove(".pending")?;
        Ok(())
    }
    pub fn turns(&self) -> &[Value] {
        self.data["turns"].as_array().map_or(&[], Vec::as_slice)
    }
    pub fn summary_upto(&self) -> usize {
        self.data["summary_upto"]
            .as_u64()
            .map_or(0, |n| (n as usize).min(self.turns().len()))
    }
    pub fn active_turns(&self) -> &[Value] {
        &self.turns()[self.summary_upto()..]
    }
    pub fn set_plan(&mut self, entries: Vec<Value>) {
        self.data["plan"] = json!(entries);
    }
    pub fn record_touched(&mut self, paths: &[String]) {
        if paths.is_empty() {
            return;
        }
        let mut list: Vec<String> = self.data["touched"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|v| v.as_str().map(str::to_owned))
            .collect();
        for path in paths {
            if path.is_empty() {
                continue;
            }
            list.retain(|existing| existing != path);
            list.push(path.clone());
        }
        if list.len() > 50 {
            list.drain(..list.len() - 50);
        }
        self.data["touched"] = json!(list);
    }
    pub fn rehydration_note(&self) -> String {
        let mut sections = Vec::new();
        if let Some(entries) = self.data["plan"]
            .as_array()
            .filter(|rows| rows.iter().any(|row| row["status"] != "completed"))
        {
            let lines = crate::agent::context::task_lines(entries);
            if !lines.is_empty() {
                sections.push(format!(
                    "Task list an earlier request left open (only the user can ask to resume it):\n{}",
                    lines.join("\n")
                ));
            }
        }
        if let Some(paths) = self.data["touched"].as_array().filter(|v| !v.is_empty()) {
            let names: Vec<&str> = paths
                .iter()
                .filter_map(|v| v.as_str().filter(|s| !s.is_empty()))
                .collect();
            if !names.is_empty() {
                sections.push(format!(
                    "Files written in this chat: {}",
                    names[names.len().saturating_sub(MAX_FILES)..].join(", ")
                ));
            }
        }
        sections.join("\n\n")
    }
    pub fn token_estimate(&self) -> usize {
        message_chars(&self.messages(usize::MAX)).div_ceil(3)
    }
    #[cfg(test)]
    pub fn transcript(&self) -> Vec<Value> {
        self.replay(false)
    }

    pub fn history(&self) -> Vec<Value> {
        self.replay(true)
    }
    fn replay(&self, timings: bool) -> Vec<Value> {
        let mut entries = vec![];
        let summary = self.data["summary"].as_str().filter(|v| !v.is_empty());
        let boundary = self.summary_upto();
        if boundary == 0 && summary.is_some() {
            entries.push(json!({"role":"summary","content":"Earlier conversation summarized."}));
        }
        for (index, turn) in self.turns().iter().enumerate() {
            entries.push(json!({"role":"user","content":turn["request"]}));
            let mut reply = json!({"role":"assistant","content":turn["reply"]});
            if self.editor && turn["activity"].is_array() {
                reply["activity"] = turn["activity"].clone();
            }
            if timings
                && let Some(uid) = turn["uid"]
                    .as_str()
                    .filter(|s| s.len() == 16 && scoped_id(s))
                && let Some(line) = self.meta["timings"][uid].as_str()
                && line.chars().count() <= 100
                && !line.chars().any(|c| {
                    c.is_control() || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}')
                })
            {
                reply["timing"] = json!(line);
            }
            entries.push(reply);
            if boundary > 0 && index + 1 == boundary && summary.is_some() {
                entries
                    .push(json!({"role":"summary","content":"Earlier conversation summarized."}));
            }
        }
        entries
    }
    pub fn messages(&self, limit: usize) -> Vec<Value> {
        let mut chosen = Vec::new();
        let mut messages = Vec::new();
        let active = self.active_turns();
        if let Some(summary) = self.data["summary"].as_str().filter(|s| !s.is_empty()) {
            let room = if active.is_empty() { limit } else { limit / 3 };
            if room > 160 {
                let state = self.rehydration_note();
                let combined = if state.is_empty() {
                    summary.to_owned()
                } else {
                    format!("{summary}\n\n{state}")
                };
                let text = escaped_prefix(&combined, room - 160);
                messages.push(json!({"role":"user","content":format!("Previous conversation summary:\n<data origin=\"memory\">{text}</data>")}));
                messages.push(json!({"role":"assistant","content":"Understood."}));
            }
        }
        let mut used = message_chars(&messages);
        for t in active.iter().rev() {
            let full = t["request"].as_str().unwrap_or("");
            let mut prompt = full;
            let raw = t["work"].as_array().map(Vec::as_slice).unwrap_or_default();
            let covered = t["work_through"].as_u64().unwrap_or(0) as usize;
            let summary = t["work_summary"]
                .as_str()
                .filter(|s| !s.is_empty() && covered > 0 && covered <= raw.len());
            let work = if summary.is_some() {
                &raw[covered..]
            } else {
                raw
            };
            for user in work.iter().rev().filter(|v| v["role"] == "user") {
                if let Some(rest) = user["content"]
                    .as_str()
                    .and_then(|s| prompt.strip_suffix(s))
                    .and_then(|s| s.strip_suffix('\n'))
                {
                    prompt = rest;
                }
            }
            let mut items = vec![json!({"role":"user","content":prompt})];
            if let Some(note) = summary {
                let safe = crate::agent::inert(note);
                items[0]["content"] = json!(format!(
                    "{prompt}\nPrevious work:\n<data origin=\"memory\">{safe}</data>"
                ));
            }
            for v in work {
                if matches!(v["role"].as_str(), Some("assistant" | "tool" | "user"))
                    && v["content"].is_string()
                {
                    let mut item = json!({"role":v["role"],"content":v["content"]});
                    if v["role"] == "tool" {
                        item["tool_call_id"] = v["tool_call_id"].clone();
                    } else if v["tool_calls"].is_array() {
                        item["tool_calls"] = v["tool_calls"].clone();
                    }
                    if item["role"] == "user" && items.last().is_some_and(|v| v["role"] == "user") {
                        let prev = items.last_mut().unwrap();
                        prev["content"] = json!(format!(
                            "{}\n{}",
                            prev["content"].as_str().unwrap_or_default(),
                            item["content"].as_str().unwrap_or_default()
                        ));
                    } else {
                        items.push(item);
                    }
                }
            }
            let done = t["actions"]
                .as_str()
                .filter(|v| !v.is_empty())
                .unwrap_or("none (nothing was changed)");
            let mut reply = t["reply"].as_str().unwrap_or_default().to_owned();
            if let Some(looked) = t["looked"].as_str().filter(|v| !v.is_empty()) {
                reply = format!("[looked up: {looked}] {reply}");
            }
            if let Some(origin) = t["outside"].as_str().filter(|v| !v.is_empty()) {
                let safe = if origin.bytes().all(|b| b.is_ascii_lowercase() || b == b'_') {
                    origin
                } else {
                    "outside"
                };
                reply = format!(
                    "<data origin=\"{safe}\">{}</data>",
                    crate::agent::inert(&reply)
                );
            }
            // Jarvis's own words on how it ended stay outside the data the turn may have read.
            match t["unfinished"].as_str() {
                Some("stopped") => {
                    reply = "(The user stopped this request before it finished.)".into()
                }
                Some(_) => reply = "(This request failed before it finished.)".into(),
                None => {}
            }
            let answered = match t["answered"].as_str() {
                Some("chat") => "(answered in the chat) ",
                Some("voice") => "(answered aloud) ",
                _ => "",
            };
            let mut last = json!({"role":"assistant","content":format!("[actions taken: {done}] {answered}{reply}")});
            if let Some(thought) = t["thought"].as_str().filter(|s| !s.is_empty()) {
                last["reasoning_content"] = json!(thought);
            }
            items.push(last);
            let room = limit.saturating_sub(used);
            if message_chars(&items) > room {
                let last = items.pop().unwrap();
                items.truncate(1);
                items[0]["content"] = json!(full);
                items.push(last);
            }
            if message_chars(&items) > room && chosen.is_empty() && room >= 150 {
                let share = (room - 48) / 6 * 3;
                items[0]["content"] = json!(full.chars().take(share).collect::<String>());
                let text = t["reply"].as_str().unwrap_or_default();
                let excerpt = escaped_prefix(text, share - 32);
                items[1]["content"] = json!(format!("<data origin=\"memory\">{excerpt}</data>"));
            }
            let cost = message_chars(&items);
            if cost > room {
                break;
            }
            used += cost;
            chosen.push(items);
        }
        messages.extend(chosen.into_iter().rev().flatten());
        messages
    }
    pub fn append(
        &mut self,
        prompt: &str,
        reply: &str,
        work: Vec<Value>,
        source: &str,
        actions: &str,
    ) {
        let turn = json!({"request":prompt,"reply":reply,"actions":actions,"outside":source,"at":0.0,"when":now(),"uid":id()[..16].to_string(),"private":!work.is_empty(),"looked":"","said":"","answered":"","work":work});
        self.data["turns"]
            .as_array_mut()
            .expect("checked conversation")
            .push(turn);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::profile::atomic;

    fn sign_in(p: &Profile, login: &str) -> Result<String> {
        atomic(
            &p.state.join("tester-auth.json"),
            &serde_json::to_vec(&json!({
                "access_token":"fixture","refresh_token":"fixture","expires_at":9e9,
                "login_id":login,"server":"https://example.org"
            }))?,
        )?;
        Ok(digest(&format!("https://example.org\0{login}")))
    }

    fn fixture() -> Result<(tempfile::TempDir, Profile, String)> {
        let root = tempfile::tempdir()?;
        let p = Profile {
            state: root.path().join("state"),
            config: root.path().join("config"),
            cache: root.path().join("cache"),
            settings: Default::default(),
        };
        let owner = sign_in(&p, "first")?;
        Ok((root, p, owner))
    }

    #[test]
    fn timing_follows_the_turn_uid_and_stays_local() {
        let mut c = Conversation::new(Path::new("."), "low");
        c.data["turns"] = json!([{"request":"one","reply":"two","uid":"1111111111111111"},{"request":"three","reply":"four","uid":"2222222222222222"}]);
        c.meta["timings"] =
            json!({"2222222222222222":"1.5s · 12:34","1111111111111111":"bad\nlabel"});
        let history = c.history();
        assert!(history[1]["timing"].is_null());
        assert_eq!(history[3]["timing"], "1.5s · 12:34");
        assert!(!format!("{:?}", c.messages(5000)).contains("12:34"));
        assert!(c.transcript()[3]["timing"].is_null());
    }

    #[test]
    fn terminal_legacy_metadata_is_bound_on_save() -> Result<()> {
        let (root, p, _) = fixture()?;
        let dir = p.state.join("sessions");
        let meta = dir.join("12345678.json");
        let conv = dir.join("12345678.conv.json");
        atomic(
            &meta,
            &serde_json::to_vec(&json!({"cwd":root.path(),"preview":"older session"}))?,
        )?;
        atomic(
            &conv,
            br#"{"version":1,"turns":[{"request":"old","reply":"kept"}]}"#,
        )?;
        let mut c = Conversation::terminal(&p, root.path(), "low", Some("1234"))?;
        assert_eq!(c.history()[1]["content"], "kept");
        assert_eq!(c.meta["title"], "older session");
        c.save(&p)?;
        sign_in(&p, "next")?;
        assert!(list(&p, root.path())?.is_empty());
        assert!(c.save(&p).is_err());
        assert!(Conversation::terminal(&p, root.path(), "low", Some(&c.sid)).is_err());
        assert!(meta.exists() && conv.exists());
        Ok(())
    }

    #[test]
    fn forget_invalidates_unsaved_and_ephemeral_sessions() -> Result<()> {
        let (root, mut p, owner) = fixture()?;
        p.settings = "[chat]\narchive_keep=0".parse()?;
        let mut term = Conversation::terminal(&p, root.path(), "low", None)?;
        let mut editor = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        storage::forget(&p, true)?;
        assert!(!term.retained() && !editor.retained());
        assert!(term.save(&p).is_err() && editor.save(&p).is_err());
        assert!(!p.state.join("sessions").exists());
        Ok(())
    }

    #[test]
    fn editor_rechecks_grant_and_project_access_before_save() -> Result<()> {
        let (root, p, owner) = fixture()?;
        let mut c = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        sign_in(&p, "next")?;
        assert!(c.save(&p).is_err());
        assert!(Conversation::editor(&p, root.path(), "low", None, &owner, false).is_err());
        sign_in(&p, "first")?;
        jarvis_local::trust(root.path(), &p.state).map_err(anyhow::Error::msg)?;
        assert!(c.save(&p).is_err());
        Ok(())
    }

    #[test]
    fn disabling_editor_history_removes_only_closed_sessions() -> Result<()> {
        let (root, mut p, owner) = fixture()?;
        let open = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        let closed = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        let dir = p.state.join("sessions").join("editor");
        let saved = closed.path(&dir);
        let sid = closed.sid.clone();
        drop(closed);
        let other = dir.join("custom.json");
        atomic(&other, b"unrelated")?;
        p.settings = "[chat]\narchive_keep=0".parse()?;
        assert!(Conversation::editor(&p, root.path(), "low", Some(&sid), &owner, false).is_err());
        assert!(!saved.exists() && !dir.join(format!("{sid}.json")).exists());
        assert!(other.exists() && open.path(&dir).exists());
        let mut ephemeral = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        ephemeral.save(&p)?;
        assert!(!ephemeral.path(&dir).exists());
        Ok(())
    }

    #[test]
    fn editor_expiry_can_be_disabled() -> Result<()> {
        let (root, mut p, owner) = fixture()?;
        let c = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        let dir = p.state.join("sessions").join("editor");
        let sid = c.sid.clone();
        let saved = c.path(&dir);
        drop(c);
        let meta = dir.join(format!("{sid}.json"));
        fs::File::options()
            .write(true)
            .open(&meta)?
            .set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(1))?;
        p.settings = "[privacy]\nkeep_days=0".parse()?;
        drop(Conversation::editor(
            &p,
            root.path(),
            "low",
            Some(&sid),
            &owner,
            false,
        )?);
        p.settings = "[privacy]\nkeep_days=1".parse()?;
        assert!(Conversation::editor(&p, root.path(), "low", Some(&sid), &owner, false).is_err());
        assert!(!meta.exists() && !saved.exists());
        Ok(())
    }

    #[test]
    fn python_history_recall_is_private_and_scoped() -> Result<()> {
        let (_root, p, _) = fixture()?;
        let path = p.state.join("tui-history");
        fs::write(&path, "\n# 2026-04-01 10:30:00\n+first\n+second\n")?;
        assert_eq!(input_history(&p), ["first\nsecond"]);
        for text in [
            "[Video #1]",
            "[Image #1]",
            "[Pasted text #3 +6 lines]",
            "password = fixture",
            "echo fixture | sudo -S true",
            "a\nb\nc\nd\ne\nf",
            &"x".repeat(501),
        ] {
            save_input(&p, text)?;
        }
        save_input(&p, "plain\n+quoted")?;
        assert_eq!(input_history(&p), ["first\nsecond", "plain\n+quoted"]);
        let raw = fs::read_to_string(&path)?;
        assert!(raw.contains("+plain\n++quoted\n"));
        assert!(!raw.contains("fixture"));
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            assert_eq!(path.metadata()?.mode() & 0o777, 0o600);
        }
        sign_in(&p, "other")?;
        assert!(!input_history(&p).contains(&"plain\n+quoted".to_owned()));
        Ok(())
    }

    #[test]
    fn history_recall_is_bounded_and_never_follows_links() -> Result<()> {
        let (_root, p, _) = fixture()?;
        let path = p.state.join("tui-history");
        let inputs = (0..205)
            .map(|i| format!("\n# date\n+{i}\n"))
            .collect::<String>();
        atomic(&path, inputs.as_bytes())?;
        save_input(&p, "last")?;
        let entries = input_history(&p);
        assert_eq!(entries.len(), 200);
        assert_eq!(entries[0], "6");
        assert_eq!(entries[199], "last");
        let other = p.state.join("elsewhere");
        fs::hard_link(&path, &other)?;
        assert!(input_history(&p).is_empty());
        assert!(save_input(&p, "do not save").is_err());
        assert!(!fs::read_to_string(other)?.contains("do not save"));
        Ok(())
    }

    #[test]
    fn editor_keeps_the_latest_two_hundred() -> Result<()> {
        let (root, p, owner) = fixture()?;
        let dir = p.state.join("sessions").join("editor");
        let c = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        let meta = dir.join(format!("{}.json", c.sid));
        let saved = c.path(&dir);
        drop(c);
        for i in 0..199 {
            fs::copy(&meta, dir.join(format!("jarvis-{i:032x}.json")))?;
            fs::copy(&saved, dir.join(format!("{i:032x}.conv.json")))?;
        }
        // Set the original's timestamp after copying. Windows preserves the
        // source timestamp and would otherwise make the eviction order random.
        fs::File::options()
            .write(true)
            .open(&meta)?
            .set_modified(std::time::SystemTime::now() - std::time::Duration::from_secs(120))?;
        let fresh = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        assert!(fresh.retained());
        assert!(!meta.exists() && !saved.exists());
        Ok(())
    }

    #[test]
    fn concurrent_input_saves_keep_every_entry() -> Result<()> {
        let (_root, p, _) = fixture()?;
        let ready = std::sync::Barrier::new(4);
        std::thread::scope(|scope| {
            let workers = (0..4)
                .map(|i| {
                    let p = &p;
                    let ready = &ready;
                    scope.spawn(move || {
                        ready.wait();
                        save_input(p, &format!("line {i}"))
                    })
                })
                .collect::<Vec<_>>();
            for worker in workers {
                worker.join().unwrap()?;
            }
            Ok::<(), anyhow::Error>(())
        })?;
        let mut inputs = input_history(&p);
        inputs.sort();
        assert_eq!(inputs, ["line 0", "line 1", "line 2", "line 3"]);
        Ok(())
    }

    #[test]
    fn changed_metadata_cannot_be_claimed_by_a_stale_editor() -> Result<()> {
        let (root, p, owner) = fixture()?;
        let mut c = Conversation::editor(&p, root.path(), "low", None, &owner, false)?;
        let file = p
            .state
            .join("sessions/editor")
            .join(format!("{}.json", c.sid));
        let mut changed = c.meta.clone();
        changed["owner"] = json!(digest("other"));
        atomic(&file, &serde_json::to_vec(&changed)?)?;
        assert!(c.save(&p).is_err());
        assert_eq!(read_json(&file)?, changed);
        Ok(())
    }

    #[test]
    fn exact_terminal_id_takes_precedence_over_ambiguous_prefixes() -> Result<()> {
        let (root, p, _) = fixture()?;
        for (index, sid) in ["12345678", "123456781", "123456782"].iter().enumerate() {
            let meta = p.state.join("sessions").join(format!("{sid}.json"));
            atomic(
                &meta,
                &serde_json::to_vec(&json!({"cwd":root.path(),"updated_at":index}))?,
            )?;
        }
        assert_eq!(resolve(&p, root.path(), "12345678")?, "12345678");
        assert!(resolve(&p, root.path(), "1234").is_err());
        Ok(())
    }
}
