//! Terminal metadata and private conversation snapshots have independent lifetimes.
use crate::{Profile, storage};
use anyhow::{Context, Result, bail, ensure};
use jarvis_engine::conversation::{Conversation, digest, id, now};
use jarvis_local::ProfileDir;
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, VecDeque},
    fs, io,
    path::{Path, PathBuf},
    sync::LazyLock,
    time::{Duration, Instant, SystemTime},
};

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
            Err(e) if is_held(&e) && Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(10));
            }
            Ok(guard) => {
                let root = p.state.join("sessions");
                recover_pending(&root, false)?;
                recover_pending(&root.join("editor"), true)?;
                recover_pending(&root.join(CALLERS), false)?;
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

/// Where the chats with the people in a call are kept (ADR 0078). Only the folder above is listed,
/// so no other chat can find, resume or search them.
const CALLERS: &str = "callers";
const INPUT_LIMIT: usize = 200;
const OWNER_PREFIX: &str = "# jarvis-owner ";

/// Whether a message may be kept for the next session. This is stricter than masking: what gives a
/// value to the name of a secret stays out, however short the value is.
fn eligible_input(text: &str) -> bool {
    static NAMED: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r#"([\w-]+)["']?\s*[:=]"#).unwrap());
    static OTHER: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(concat!(
            r"(?i:\bbearer\s+\S+|data:(?:image|video)/)",
            r"|\[Image #|\[Video #|\[Pasted text #|\[redacted\]|[\u202a-\u202e\u2066-\u2069]"
        ))
        .unwrap()
    });
    !text.trim().is_empty()
        && text.chars().nth(500).is_none()
        && text.lines().nth(5).is_none()
        && !jarvis_local::credential_input(text)
        && !OTHER.is_match(text)
        && !NAMED
            .captures_iter(text)
            .any(|named| jarvis_local::is_secret_field(&named[1]))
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
            && meta["effort"]
                .as_str()
                .is_some_and(jarvis_contracts::is_effort)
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

/// Delete old calls as any other chat opens: who tried the mode once may never start it again.
/// The caller holds the session lock. A failure keeps no chat from opening, and what to tell the user
/// of it comes back.
fn expire_calls_beside(p: &Profile) -> Option<String> {
    let root = p.state.join("sessions").join(CALLERS);
    if root.is_dir() {
        expire_calls_in(p, &root)
    } else {
        None
    }
}
fn expire_calls_in(p: &Profile, root: &Path) -> Option<String> {
    let why = expire_calls(root, p.number("privacy", "keep_days", 30)).err()?;
    Some(storage::redacted(&format!(
        "Old calls could not be deleted from {}. They hold what other people said. {why}",
        root.display()
    )))
}

/// Whether another client holds the lock that could not be had.
fn is_held(why: &anyhow::Error) -> bool {
    why.downcast_ref::<io::Error>().is_some_and(|why| {
        matches!(
            why.kind(),
            io::ErrorKind::WouldBlock | io::ErrorKind::AlreadyExists
        )
    })
}

/// Delete the calls that were last used longer ago than this. They hold what other people said. One
/// that still runs is passed over, and one that cannot be deleted does not keep the others.
fn expire_calls(root: &Path, days: usize) -> Result<()> {
    let age = Duration::from_secs((days as u64).saturating_mul(86400));
    let Some(cutoff) = SystemTime::now().checked_sub(age).filter(|_| days > 0) else {
        return Ok(());
    };
    let directory = ProfileDir::open(root, false)?;
    // Each call with its files, and when each was written.
    let mut calls = BTreeMap::<String, Vec<(String, SystemTime)>>::new();
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        let name = entry.file_name();
        let Some((name, (id, _))) = name.to_str().and_then(|n| Some((n, n.split_once('.')?)))
        else {
            continue;
        };
        let meta = entry.path().symlink_metadata()?;
        if scoped_id(id) && meta.is_file() {
            let file = (name.to_owned(), meta.modified()?);
            calls.entry(id.into()).or_default().push(file);
        }
    }
    let mut failed = None;
    for (id, files) in calls {
        let lock = format!("{id}.lock");
        // The lock is no sign of use: an attempt to delete makes one, too.
        let words = files.iter().filter(|(name, _)| *name != lock);
        let last = words.map(|(_, written)| *written).max();
        if last.unwrap_or(files[0].1) >= cutoff {
            continue;
        }
        let _lease = match editor_lease(&root.join(&lock)) {
            Ok(lease) => lease,
            Err(why) if is_held(&why) => continue,
            Err(why) => {
                failed.get_or_insert(why);
                continue;
            }
        };
        // The lock goes last, so that a call that was deleted in part is found again. Windows deletes it as it
        // is let go, and not before.
        let last = cfg!(unix).then_some(&lock);
        let others = files.iter().map(|(name, _)| name);
        for name in others.filter(|name| **name != lock).chain(last) {
            if let Err(why) = directory.remove(name) {
                failed.get_or_insert(why.into());
                break;
            }
        }
    }
    failed.map_or(Ok(()), Err)
}

/// A conversation and where it is kept.
pub struct Session {
    pub conv: Conversation,
    root: Option<PathBuf>,
    editor: bool,
    folder: PathBuf,
    generation: Option<String>,
    old: Option<String>,
    lease: Option<fs::File>,
    /// What the user is told as it opens, when something was wrong.
    pub notice: Option<String>,
}
/// A call in which nobody asked anything leaves nothing behind, not even its lock.
#[cfg(unix)]
impl Drop for Session {
    fn drop(&mut self) {
        if let (Some(root), Some(_), None) = (&self.root, &self.lease, &self.old)
            && self.conv.meta["kind"] == CALLERS
            && let Ok(directory) = ProfileDir::open(root, false)
        {
            let _ = directory.remove(&format!("{}.lock", self.conv.sid));
        }
    }
}
impl Session {
    pub fn new(folder: &Path, effort: &str) -> Self {
        Self {
            conv: Conversation::new(folder, effort, now()),
            root: None,
            editor: false,
            folder: folder.to_owned(),
            generation: None,
            old: None,
            lease: None,
            notice: None,
        }
    }
    fn path(&self, directory: &Path) -> PathBuf {
        directory.join(format!(
            "{}.conv.json",
            self.conv.sid.trim_start_matches("jarvis-")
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
        c.notice = expire_calls_beside(p);
        c.generation = Some(generation(&root)?);
        if let Some(prefix) = resume {
            c.conv.sid = resolve(p, folder, prefix)?;
            c.conv.meta = terminal_meta(
                &root.join(format!("{}.json", c.conv.sid)),
                &c.conv.sid,
                folder,
                &owner,
                &project,
            )?;
            c.load(&root)?;
        }
        c.conv.meta["owner"] = json!(owner);
        c.conv.meta["project"] = json!(project);
        c.root = Some(root);
        ensure!(c.current_owner(p) && c.retained(), "Session unavailable");
        Ok(c)
    }

    /// A new chat with the people in a call. It works in the folder that keeps it, since it has
    /// nothing to do with any of the user's.
    pub fn callers(p: &Profile, effort: &str) -> Result<Self> {
        let _guard = session_lock(p)?;
        let sessions = p.state.join("sessions");
        ProfileDir::open(&sessions, true)?.restrict()?;
        let root = sessions.join(CALLERS);
        let generation = generation(&root)?;
        let root = storage::canonical(&root)?;
        let mut c = Self::new(&root, effort);
        c.notice = expire_calls_in(p, &root);
        c.generation = Some(generation);
        c.conv.meta["owner"] = json!(account(p)?);
        c.conv.meta["project"] = json!(folder_id(&root)?);
        c.conv.meta["kind"] = json!(CALLERS);
        // While it is held, no other chat takes the call for an old one.
        c.lease = Some(editor_lease(&root.join(format!("{}.lock", c.conv.sid)))?);
        c.root = Some(root);
        ensure!(c.current_owner(p) && c.retained(), "Session unavailable");
        Ok(c)
    }
    pub fn folder(&self) -> &Path {
        &self.folder
    }

    fn load(&mut self, directory: &Path) -> Result<()> {
        let mut value = read_json(&self.path(directory))?;
        ensure!(
            value.get("version").is_none_or(|v| v == 1) && value["turns"].is_array(),
            "Unsupported conversation format"
        );
        self.old = Some(digest(&value.to_string()));
        value["version"] = json!(1);
        self.conv.data = value;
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
        c.conv.sid = name;
        let project = folder_id(folder)?;
        c.conv.meta = json!({
            "version": 1,
            "owner": scope,
            "project": project,
            "trusted": trusted,
            "effort": effort,
            "mode": "coding",
        });
        let dir = p.state.join("sessions").join("editor");
        let _lock = session_lock(p)?;
        c.notice = expire_calls_beside(p);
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
        let path = dir.join(format!("{}.json", c.conv.sid));
        if sid.is_some() {
            ensure!(path.is_file(), "Session unavailable");
        }
        c.lease = Some(editor_lease(&path.with_extension("lock"))?);
        if sid.is_some() {
            let meta = editor_meta(&path)?;
            for k in ["owner", "trusted", "project"] {
                ensure!(meta[k] == c.conv.meta[k], "Editor session scope changed");
            }
            c.conv.meta = meta;
            c.load(&dir)?;
        } else {
            c.persist(p)?;
            prune_editor(&dir, days, keep)?;
        }
        ensure!(c.current_owner(p) && c.retained(), "Session unavailable");
        Ok(c)
    }

    pub fn current_owner(&self, p: &Profile) -> bool {
        if self.conv.meta.get("owner").is_none() {
            return self.root.is_none() && !self.editor;
        }
        account(p).is_ok_and(|v| self.conv.meta["owner"] == v)
            && folder_id(&self.folder).is_ok_and(|v| self.conv.meta["project"] == v)
            && (!self.editor
                || storage::trusted(p).is_ok_and(|paths| {
                    self.conv.meta["trusted"]
                        == paths.contains(self.folder.to_string_lossy().as_ref())
                }))
    }

    /// Whether this chat may go on with what it runs in the background.
    pub fn job_guard(&self, p: Profile) -> std::sync::Arc<dyn Fn() -> bool + Send + Sync> {
        // No history, access token or file lease travels with a command.
        let binding = Self {
            conv: Conversation {
                sid: self.conv.sid.clone(),
                meta: json!({"owner":self.conv.meta["owner"],"project":self.conv.meta["project"]}),
                data: Value::Null,
            },
            root: self.root.clone(),
            folder: self.folder.clone(),
            generation: self.generation.clone(),
            old: self.old.as_ref().map(|_| String::new()),
            editor: false,
            lease: None,
            notice: None,
        };
        std::sync::Arc::new(move || {
            binding.retained()
                && binding.current_owner(&p)
                && binding.conv.meta["owner"]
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
                .join(format!("{}.json", self.conv.sid))
                .symlink_metadata()
                .is_ok_and(|m| m.is_file())
    }
    pub fn media_dir(&self) -> Option<PathBuf> {
        let path = self.root.as_ref()?.join(&self.conv.sid).join("media");
        if self.editor || !scoped_id(&self.conv.sid) {
            return None;
        }
        ProfileDir::open(&path, false).ok().map(|_| path)
    }

    pub fn compact_lease(&self) -> Result<Option<fs::File>> {
        let Some(root) = &self.root else {
            return Ok(None);
        };
        let guard =
            editor_lease(&root.join(format!("{}.compact.lock", self.conv.sid))).map_err(|e| {
                if is_held(&e) {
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
        let name = format!("{}.compact-attempt", self.conv.sid);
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
        let name = format!("{}.compact-attempt", self.conv.sid);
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
                &format!("{}.before-compact", self.conv.sid),
                &serde_json::to_vec(&self.conv.data)?,
            )?;
        }
        Ok(())
    }

    pub fn save_turn(&mut self, p: &Profile, media: &[jarvis_engine::Original]) -> Result<()> {
        let old = self.old.clone();
        let result = if media.is_empty() {
            self.save(p)
        } else {
            self.save_attachments(p, media)
                .context("Could not save the attached media with this conversation")
        };
        if result.is_err() && self.old == old {
            self.conv.data["turns"].as_array_mut().unwrap().pop();
        }
        result
    }

    fn save_attachments(&mut self, p: &Profile, media: &[jarvis_engine::Original]) -> Result<()> {
        let _guard = session_lock(p)?;
        ensure!(
            !self.editor && scoped_id(&self.conv.sid) && self.current_owner(p) && self.retained(),
            "Session unavailable"
        );
        let root = self.root.as_ref().context("Missing session directory")?;
        let path = root.join(&self.conv.sid).join("media");
        let directory = ProfileDir::open(&path, true)?;
        directory.restrict()?;
        let turn = self.conv.data["turns"]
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
            let name = format!("{uid}-{number}.{}", original.extension);
            lines.push(format!(
                "{} {number}: sessions/{}/media/{name}",
                original.kind, self.conv.sid
            ));
            staged.push((name, directory.stage(&original.bytes, 0o600, || Ok(()))?));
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
        let previous = (
            self.conv.data.clone(),
            self.conv.meta.clone(),
            self.old.clone(),
        );
        let result = self.publish(p);
        if result.is_err() && previous.2 == self.old {
            self.conv.data = previous.0;
            self.conv.meta = previous.1;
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
        let metadata = root.join(format!("{}.json", self.conv.sid));
        let file = self.path(root);
        if let Some(old) = &self.old {
            let saved = read_json(&metadata)?;
            if self.editor {
                ensure!(
                    ["owner", "trusted", "project"]
                        .iter()
                        .all(|&k| saved[k] == self.conv.meta[k]),
                    "Editor session scope changed"
                );
            } else {
                ensure!(
                    saved["cwd"] == self.conv.meta["cwd"]
                        && ["owner", "project", "session_id"]
                            .iter()
                            .all(|&k| saved.get(k).is_none_or(|v| v == &self.conv.meta[k])),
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
        self.conv.data["saved_at"] = json!(now());
        self.conv.data["revision"] = json!(id());
        if !self.editor {
            self.conv.meta["updated_at"] = json!(now());
            self.conv.meta["turns"] = json!(self.conv.turns().len());
            self.conv.meta["context_tokens"] = json!(self.conv.token_estimate());
            if self.conv.meta["preview"].as_str().unwrap_or("").is_empty() {
                self.conv.meta["preview"] = json!(
                    self.conv
                        .turns()
                        .first()
                        .and_then(|t| t["request"].as_str())
                        .unwrap_or("")
                        .chars()
                        .take(72)
                        .collect::<String>()
                );
            }
        }
        let mut bytes = serde_json::to_vec(&self.conv.data)?;
        if bytes.len() > SNAPSHOT_BYTES {
            let mut reduced = self.conv.data.clone();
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
            self.conv.data = reduced;
            bytes = serde_json::to_vec(&self.conv.data)?;
            if !self.editor {
                self.conv.meta["turns"] = json!(self.conv.turns().len());
            }
            self.conv.meta["context_tokens"] = json!(self.conv.token_estimate());
        }
        let directory = ProfileDir::open(root, false)?;
        // Stage both files before publishing either. The conversation is the commit point.
        let name = file
            .file_name()
            .and_then(|n| n.to_str())
            .context("Invalid session file")?;
        let meta_name = format!("{}.json", self.conv.sid);
        for target in [name, meta_name.as_str()] {
            match directory.metadata(target) {
                Ok(meta) => ensure!(meta.regular && meta.single, "Invalid session file"),
                Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                Err(e) => return Err(e.into()),
            }
        }
        let snapshot = directory.stage(&bytes, 0o600, || Ok(()))?;
        let pending = serde_json::to_vec(
            &json!({"session":self.conv.sid,"revision":self.conv.data["revision"],"metadata":self.conv.meta}),
        )?;
        ensure!(
            pending.len() <= SNAPSHOT_BYTES,
            "Session metadata too large"
        );
        let staged = directory.stage(&serde_json::to_vec(&self.conv.meta)?, 0o600, || Ok(()))?;
        directory.private(".pending", &pending)?;
        snapshot.publish(name, true)?;
        self.old = Some(digest(&self.conv.data.to_string()));
        directory.sync()?;
        if staged.publish(&meta_name, true).is_err() {
            return recover_pending(root, self.editor);
        }
        directory.sync()?;
        directory.remove(".pending")?;
        Ok(())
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
        let summary = self.conv.data["summary"].as_str().filter(|v| !v.is_empty());
        let boundary = self.conv.summary_upto();
        if boundary == 0 && summary.is_some() {
            entries.push(json!({"role":"summary","content":"Earlier conversation summarized."}));
        }
        for (index, turn) in self.conv.turns().iter().enumerate() {
            let request = turn["request"].as_str().unwrap_or_default();
            entries.push(match jarvis_engine::agent::woken_by(request) {
                Some(news) => json!({"role":"notice","content":news}),
                None => json!({"role":"user","content":turn["request"]}),
            });
            let mut reply = json!({"role":"assistant","content":turn["reply"]});
            if self.editor && turn["activity"].is_array() {
                reply["activity"] = turn["activity"].clone();
            }
            if timings
                && let Some(uid) = turn["uid"]
                    .as_str()
                    .filter(|s| s.len() == 16 && scoped_id(s))
                && let Some(line) = self.conv.meta["timings"][uid].as_str()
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
        let mut c = Session::new(Path::new("."), "low");
        c.conv.data["turns"] = json!([{"request":"one","reply":"two","uid":"1111111111111111"},{"request":"three","reply":"four","uid":"2222222222222222"}]);
        c.conv.meta["timings"] =
            json!({"2222222222222222":"1.5s · 12:34","1111111111111111":"bad\nlabel"});
        let history = c.history();
        assert!(history[1]["timing"].is_null());
        assert_eq!(history[3]["timing"], "1.5s · 12:34");
        assert!(!format!("{:?}", c.conv.messages(5000)).contains("12:34"));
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
        let mut c = Session::terminal(&p, root.path(), "low", Some("1234"))?;
        assert_eq!(c.history()[1]["content"], "kept");
        assert_eq!(c.conv.meta["title"], "older session");
        c.save(&p)?;
        sign_in(&p, "next")?;
        assert!(list(&p, root.path())?.is_empty());
        assert!(c.save(&p).is_err());
        assert!(Session::terminal(&p, root.path(), "low", Some(&c.conv.sid)).is_err());
        assert!(meta.exists() && conv.exists());
        Ok(())
    }

    #[test]
    fn forget_invalidates_unsaved_and_ephemeral_sessions() -> Result<()> {
        let (root, mut p, owner) = fixture()?;
        p.settings = "[chat]\narchive_keep=0".parse()?;
        let mut term = Session::terminal(&p, root.path(), "low", None)?;
        let mut editor = Session::editor(&p, root.path(), "low", None, &owner, false)?;
        storage::forget(&p, true)?;
        assert!(!term.retained() && !editor.retained());
        assert!(term.save(&p).is_err() && editor.save(&p).is_err());
        assert!(!p.state.join("sessions").exists());
        Ok(())
    }

    #[test]
    fn editor_rechecks_grant_and_project_access_before_save() -> Result<()> {
        let (root, p, owner) = fixture()?;
        let mut c = Session::editor(&p, root.path(), "low", None, &owner, false)?;
        sign_in(&p, "next")?;
        assert!(c.save(&p).is_err());
        assert!(Session::editor(&p, root.path(), "low", None, &owner, false).is_err());
        sign_in(&p, "first")?;
        jarvis_local::trust(root.path(), &p.state).map_err(anyhow::Error::msg)?;
        assert!(c.save(&p).is_err());
        Ok(())
    }

    #[test]
    fn disabling_editor_history_removes_only_closed_sessions() -> Result<()> {
        let (root, mut p, owner) = fixture()?;
        let open = Session::editor(&p, root.path(), "low", None, &owner, false)?;
        let closed = Session::editor(&p, root.path(), "low", None, &owner, false)?;
        let dir = p.state.join("sessions").join("editor");
        let saved = closed.path(&dir);
        let sid = closed.conv.sid.clone();
        drop(closed);
        let other = dir.join("custom.json");
        atomic(&other, b"unrelated")?;
        p.settings = "[chat]\narchive_keep=0".parse()?;
        assert!(Session::editor(&p, root.path(), "low", Some(&sid), &owner, false).is_err());
        assert!(!saved.exists() && !dir.join(format!("{sid}.json")).exists());
        assert!(other.exists() && open.path(&dir).exists());
        let mut ephemeral = Session::editor(&p, root.path(), "low", None, &owner, false)?;
        ephemeral.save(&p)?;
        assert!(!ephemeral.path(&dir).exists());
        Ok(())
    }

    #[test]
    fn editor_expiry_can_be_disabled() -> Result<()> {
        let (root, mut p, owner) = fixture()?;
        let c = Session::editor(&p, root.path(), "low", None, &owner, false)?;
        let dir = p.state.join("sessions").join("editor");
        let sid = c.conv.sid.clone();
        let saved = c.path(&dir);
        drop(c);
        let meta = dir.join(format!("{sid}.json"));
        fs::File::options()
            .write(true)
            .open(&meta)?
            .set_modified(std::time::UNIX_EPOCH + std::time::Duration::from_secs(1))?;
        p.settings = "[privacy]\nkeep_days=0".parse()?;
        drop(Session::editor(
            &p,
            root.path(),
            "low",
            Some(&sid),
            &owner,
            false,
        )?);
        p.settings = "[privacy]\nkeep_days=1".parse()?;
        assert!(Session::editor(&p, root.path(), "low", Some(&sid), &owner, false).is_err());
        assert!(!meta.exists() && !saved.exists());
        Ok(())
    }

    const OPENS: [fn(&Profile, &Path) -> Result<Session>; 2] = [
        |p, folder| Session::terminal(p, folder, "low", None),
        |p, folder| Session::editor(p, folder, "low", None, &account(p)?, false),
    ];

    /// The files of a call.
    fn files(p: &Profile, id: &str) -> Vec<PathBuf> {
        let all = fs::read_dir(p.state.join("sessions").join(CALLERS)).unwrap();
        all.map(|one| one.unwrap().path())
            .filter(|one| one.file_name().unwrap().to_str().unwrap().starts_with(id))
            .collect()
    }
    /// As if the call had been used last a day before it is deleted.
    fn age(p: &Profile, id: &str) {
        let old = SystemTime::now() - Duration::from_secs(31 * 86400);
        // On Windows nobody else can open the lock while it is held.
        let is_open = |path: &PathBuf| cfg!(unix) || path.extension() != Some("lock".as_ref());
        for path in files(p, id).into_iter().filter(is_open) {
            let file = fs::File::options().write(true).open(path).unwrap();
            file.set_modified(old).unwrap();
        }
    }
    /// A call that is over, and was used last so long ago.
    fn old_call(p: &Profile) -> Result<String> {
        let mut call = Session::callers(p, "low")?;
        call.save(p)?;
        let id = call.conv.sid.clone();
        drop(call);
        age(p, &id);
        Ok(id)
    }

    /// Who tries the mode for callers once may never start it again.
    #[test]
    fn any_chat_that_opens_deletes_the_calls_past_their_days() -> Result<()> {
        let (root, p, _) = fixture()?;
        for open in OPENS {
            let mut recent = Session::callers(&p, "low")?;
            recent.save(&p)?;
            let recent = recent.conv.sid.clone();
            let old = old_call(&p)?;
            assert!(!files(&p, &old).is_empty());
            assert_eq!(open(&p, root.path())?.notice, None);
            assert_eq!(files(&p, &old), [] as [PathBuf; 0], "an old call stayed");
            assert!(files(&p, &recent).len() > 1, "a recent call went");
        }
        Ok(())
    }

    /// An attempt that failed leaves a new lock. On Windows it leaves none.
    #[cfg(unix)]
    #[test]
    fn an_old_call_with_a_new_lock_is_old() -> Result<()> {
        let (root, p, _) = fixture()?;
        let old = old_call(&p)?;
        let lock = p
            .state
            .join("sessions")
            .join(CALLERS)
            .join(format!("{old}.lock"));
        fs::remove_file(&lock)?;
        fs::write(&lock, "")?;
        Session::terminal(&p, root.path(), "low", None)?;
        assert_eq!(files(&p, &old), [] as [PathBuf; 0]);
        Ok(())
    }

    /// A call may be open for days without a word.
    #[test]
    fn a_call_that_still_runs_is_not_deleted_as_an_old_one() -> Result<()> {
        let (root, p, _) = fixture()?;
        let another = |p: &Profile, _: &Path| Session::callers(p, "low");
        for open in [OPENS[0], OPENS[1], another] {
            let mut call = Session::callers(&p, "low")?;
            call.save(&p)?;
            let id = call.conv.sid.clone();
            age(&p, &id);
            let before = files(&p, &id);
            assert_eq!(open(&p, root.path())?.notice, None);
            assert_eq!(files(&p, &id), before, "a running call lost its files");
            call.save(&p)?;
            drop(call);
            age(&p, &id);
            open(&p, root.path())?;
            assert_eq!(
                files(&p, &id),
                [] as [PathBuf; 0],
                "it stayed after its end"
            );
        }
        Ok(())
    }

    #[cfg(unix)]
    #[test]
    fn a_chat_that_opens_says_that_old_calls_could_not_be_deleted() -> Result<()> {
        use std::os::unix::fs::PermissionsExt;
        let (root, p, _) = fixture()?;
        let calls = p.state.join("sessions").join(CALLERS);
        for open in OPENS {
            let old = old_call(&p)?;
            fs::set_permissions(&calls, fs::Permissions::from_mode(0o500))?;
            let told = open(&p, root.path());
            fs::set_permissions(&calls, fs::Permissions::from_mode(0o700))?;
            let told = told?.notice.clone().unwrap();
            assert!(told.starts_with("Old calls could not be deleted"), "{told}");
            assert!(told.contains(calls.to_str().unwrap()), "{told}");
            assert!(!files(&p, &old).is_empty());
            assert_eq!(open(&p, root.path())?.notice, None);
            assert!(files(&p, &old).is_empty());
        }
        Ok(())
    }

    #[cfg(unix)]
    #[test]
    fn a_call_in_which_nobody_asked_leaves_nothing() -> Result<()> {
        let (_root, p, _) = fixture()?;
        let quiet = Session::callers(&p, "low")?;
        let quiet_id = quiet.conv.sid.clone();
        assert!(!files(&p, &quiet_id).is_empty(), "it holds its lock");
        drop(quiet);
        assert!(files(&p, &quiet_id).is_empty());
        let mut call = Session::callers(&p, "low")?;
        call.save(&p)?;
        let id = call.conv.sid.clone();
        let kept = files(&p, &id).len();
        drop(call);
        assert_eq!(files(&p, &id).len(), kept);
        Ok(())
    }

    #[cfg(unix)]
    #[test]
    fn one_call_that_cannot_be_deleted_does_not_keep_the_others() -> Result<()> {
        let (root, p, _) = fixture()?;
        let calls = p.state.join("sessions").join(CALLERS);
        let mut old = vec![];
        for _ in 0..3 {
            let mut call = Session::callers(&p, "low")?;
            call.save(&p)?;
            old.push(call.conv.sid.clone());
        }
        for one in &old {
            age(&p, one);
        }
        // The first that is come to. Its lock is a link, which is never followed.
        let stuck = old.iter().min().unwrap();
        let lock = calls.join(format!("{stuck}.lock"));
        fs::remove_file(&lock)?;
        std::os::unix::fs::symlink(root.path().join("elsewhere"), &lock)?;
        let chat = Session::terminal(&p, root.path(), "low", None)?;
        assert!(chat.notice.is_some());
        for one in &old {
            assert_eq!(files(&p, one).is_empty(), one != stuck);
        }
        assert!(!root.path().join("elsewhere").exists());
        Ok(())
    }

    #[cfg(unix)]
    #[test]
    fn calls_that_cannot_be_deleted_keep_no_chat_from_opening() -> Result<()> {
        let (root, p, _) = fixture()?;
        let elsewhere = root.path().join("elsewhere");
        fs::create_dir(&elsewhere)?;
        fs::create_dir_all(p.state.join("sessions"))?;
        // Never followed, so what is behind it stays and the calls cannot be read.
        let calls = p.state.join("sessions").join(CALLERS);
        std::os::unix::fs::symlink(&elsewhere, &calls)?;
        assert!(expire_calls(&calls, 30).is_err(), "the link was followed");
        for open in OPENS {
            assert!(open(&p, root.path())?.notice.is_some());
        }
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
            "Cookie: theme=dark",
            "db_passwd : hunter2",
            "my-api-key=x",
            "{\"password\": \"x\"}",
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
        let c = Session::editor(&p, root.path(), "low", None, &owner, false)?;
        let meta = dir.join(format!("{}.json", c.conv.sid));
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
        let fresh = Session::editor(&p, root.path(), "low", None, &owner, false)?;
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
        let mut c = Session::editor(&p, root.path(), "low", None, &owner, false)?;
        let file = p
            .state
            .join("sessions/editor")
            .join(format!("{}.json", c.conv.sid));
        let mut changed = c.conv.meta.clone();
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
