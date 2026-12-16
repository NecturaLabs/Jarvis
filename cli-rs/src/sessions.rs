//! Terminal metadata and private conversation snapshots have independent lifetimes.
use crate::{
    Profile,
    profile::{atomic, private_dir},
    storage,
};
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs,
    path::{Path, PathBuf},
};
use uuid::Uuid;

pub fn digest(input: &str) -> String {
    format!("{:x}", Sha256::digest(input.as_bytes()))
}
pub fn now() -> f64 {
    chrono::Utc::now().timestamp_millis() as f64 / 1000.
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
pub fn list(p: &Profile, folder: &Path) -> Result<Vec<Value>> {
    let root = p.state.join("sessions");
    if !root.try_exists()? {
        return Ok(vec![]);
    }
    ensure!(root.symlink_metadata()?.is_dir(), "Invalid session folder");
    let mut entries = vec![];
    for item in fs::read_dir(&root)? {
        let path = item?.path();
        let Some(sid) = path
            .file_stem()
            .and_then(|s| s.to_str())
            .filter(|s| scoped_id(s))
        else {
            continue;
        };
        if path.extension().is_none_or(|ext| ext != "json") {
            continue;
        }
        let Ok(data) = storage::read_json(&path) else {
            continue;
        };
        if data["session_id"] == sid
            && data["cwd"].as_str().map(Path::new) == Some(folder)
            && data["updated_at"].is_number()
        {
            entries.push(data);
        }
    }
    entries.sort_by(|a, b| {
        b["updated_at"]
            .as_f64()
            .unwrap_or_default()
            .total_cmp(&a["updated_at"].as_f64().unwrap_or_default())
    });
    Ok(entries)
}
pub fn resolve(p: &Profile, folder: &Path, prefix: &str) -> Result<String> {
    let prefix = prefix.trim().to_ascii_lowercase();
    ensure!(
        !prefix.is_empty() && prefix.len() <= 32 && prefix.bytes().all(|b| b.is_ascii_hexdigit()),
        "Invalid session id"
    );
    let mut found = None;
    for entry in list(p, folder)? {
        if let Some(s) = entry["session_id"]
            .as_str()
            .filter(|s| s.starts_with(&prefix))
        {
            if s == prefix {
                return Ok(s.to_owned());
            }
            ensure!(found.is_none(), "Ambiguous session prefix");
            found = Some(s.to_owned());
        }
    }
    found.context("No session with this ID in the project")
}
pub struct Conversation {
    pub sid: String,
    pub meta: Value,
    pub data: Value,
    root: Option<PathBuf>,
    editor: bool,
    generation: Option<String>,
    old: Option<String>,
    lease: Option<fs::File>,
}
impl Conversation {
    pub fn new(folder: &Path, effort: &str) -> Self {
        let sid = id()[..12].to_owned();
        let data = json!({"version":1,"summary":"","summary_outside":false,"summary_private":false,"saved_at":0.0,"revision":"","turns":[],"views":{},"budgets":{},"session":"","era":""});
        let meta = json!({"session_id":sid,"cwd":folder,"updated_at":now(),"effort":effort,"preview":"","title":"","timings":{},"turns":0,"context_tokens":0});
        Self {
            sid,
            meta,
            data,
            root: None,
            editor: false,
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
        let root = p.state.join("sessions");
        if let Some(prefix) = resume {
            c.sid = resolve(p, folder, prefix)?;
            c.meta = storage::read_json(&root.join(format!("{}.json", c.sid)))?;
            ensure!(
                c.meta["cwd"].as_str().map(Path::new) == Some(folder),
                "Session belongs to another folder"
            );
            c.load(&root)?;
        }
        c.root = Some(root);
        Ok(c)
    }
    fn load(&mut self, directory: &Path) -> Result<()> {
        let path = self.path(directory);
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            let mode = path.symlink_metadata()?;
            ensure!(
                mode.nlink() == 1 && mode.mode() & 0o077 == 0,
                "Conversation is not private"
            );
        }
        let value = storage::read_json(&path)?;
        ensure!(
            value["version"] == 1 && value["turns"].is_array(),
            "Unsupported conversation format"
        );
        self.old = Some(digest(&value.to_string()));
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
        let mut c = Self::new(folder, effort);
        c.editor = true;
        let name = sid
            .map(str::to_owned)
            .unwrap_or_else(|| format!("jarvis-{}", id()));
        ensure!(
            name.len() == 39 && name.strip_prefix("jarvis-").is_some_and(scoped_id),
            "Invalid editor session"
        );
        c.sid = name;
        let project = folder_id(folder)?;
        c.meta =
            json!({"version":1,"owner":scope,"project":project,"trusted":trusted,"effort":effort});
        if p.setting("chat", "archive_keep")
            .and_then(|i| i.as_integer())
            == Some(0)
        {
            ensure!(sid.is_none(), "Session history disabled");
            return Ok(c);
        }
        let dir = p.state.join("sessions/editor");
        let _lock = storage::lock(&p.state.join("sessions.lock"))?;
        private_dir(&p.state.join("sessions"))?;
        private_dir(&dir)?;
        let marker = dir.join(".generation");
        ensure!(!marker.is_symlink(), "Invalid editor generation");
        if !marker.try_exists()? {
            atomic(&marker, id().as_bytes())?;
        }
        c.generation = Some(fs::read_to_string(marker)?);
        c.lease = Some(storage::lock(&dir.join(format!("{}.lock", c.sid)))?);
        if sid.is_some() {
            let meta = storage::read_json(&dir.join(format!("{}.json", c.sid)))?;
            for k in ["owner", "trusted", "project", "version"] {
                ensure!(meta[k] == c.meta[k], "Editor session scope changed");
            }
            ensure!(
                matches!(
                    meta["effort"].as_str(),
                    Some("low" | "medium" | "none" | "high")
                ),
                "Invalid saved effort"
            );
            c.meta = meta;
            c.load(&dir)?;
        }
        c.root = Some(dir);
        if sid.is_none() {
            c.persist()?;
        }
        Ok(c)
    }
    pub fn retained(&self) -> bool {
        let Some(root) = self.root.as_deref() else {
            return true;
        };
        if root.is_symlink() {
            return false;
        }
        if let Some(expected) = &self.generation
            && fs::read_to_string(root.join(".generation")).ok().as_ref() != Some(expected)
        {
            return false;
        }
        self.old.is_none() || root.join(format!("{}.json", self.sid)).is_file()
    }
    pub fn save(&mut self, p: &Profile) -> Result<()> {
        if self.root.is_none() {
            return Ok(());
        }
        let _guard = storage::lock(&p.state.join("sessions.lock"))?;
        self.persist()
    }
    fn persist(&mut self) -> Result<()> {
        let Some(root) = &self.root else {
            return Ok(());
        };
        ensure!(self.retained(), "This conversation was forgotten");
        let file = self.path(root);
        if let Some(old) = &self.old {
            let content = storage::read_json(&file)?;
            ensure!(
                digest(&content.to_string()) == *old,
                "Another process changed this conversation"
            );
        } else if file.try_exists()? {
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
        let bytes = serde_json::to_vec(&self.data)?;
        atomic(&file, &bytes)?;
        self.old = Some(digest(&self.data.to_string()));
        atomic(
            &root.join(format!("{}.json", self.sid)),
            &serde_json::to_vec(&self.meta)?,
        )?;
        Ok(())
    }
    pub fn turns(&self) -> &[Value] {
        self.data["turns"].as_array().map_or(&[], Vec::as_slice)
    }
    pub fn token_estimate(&self) -> usize {
        self.data["turns"].to_string().chars().count().div_ceil(4)
    }
    pub fn history(&self) -> Vec<Value> {
        let mut entries = vec![];
        if let Some(summary) = self.data["summary"].as_str().filter(|v| !v.is_empty()) {
            entries.push(json!({"role":"assistant","content":summary}));
        }
        for turn in self.turns() {
            entries.push(json!({"role":"user","content":turn["request"]}));
            entries.push(json!({"role":"assistant","content":turn["reply"]}));
        }
        entries
    }
    pub fn messages(&self, limit: usize) -> Vec<Value> {
        let mut chosen = Vec::new();
        let mut used = 0;
        for t in self.turns().iter().rev() {
            let mut items =
                vec![json!({"role":"user","content":t["request"].as_str().unwrap_or("")})];
            for v in t["work"].as_array().into_iter().flatten() {
                if matches!(v["role"].as_str(), Some("assistant" | "tool"))
                    && v["content"].is_string()
                {
                    let mut item = json!({"role":v["role"],"content":v["content"]});
                    if v["role"] == "tool" {
                        item["tool_call_id"] = v["tool_call_id"].clone();
                    } else if v["tool_calls"].is_array() {
                        item["tool_calls"] = v["tool_calls"].clone();
                    }
                    items.push(item);
                }
            }
            items.push(json!({"role":"assistant","content":t["reply"].as_str().unwrap_or("")}));
            used += items.iter().map(|v| v.to_string().len()).sum::<usize>();
            if used > limit {
                break;
            }
            chosen.push(items);
        }
        let mut messages = Vec::new();
        if let Some(summary) = self.data["summary"].as_str().filter(|s| !s.is_empty()) {
            messages.push(json!({"role":"assistant","content":format!("Previous conversation summary:\n{summary}")}));
        }
        messages.extend(chosen.into_iter().rev().flatten());
        messages
    }
    pub fn append(&mut self, prompt: &str, reply: &str, work: Vec<Value>, source: &str) {
        let turn = json!({"request":prompt,"reply":reply,"actions":"","outside":source,"at":0.0,"when":now(),"uid":id()[..16].to_string(),"private":!work.is_empty(),"looked":"","said":"","answered":"","work":work});
        self.data["turns"]
            .as_array_mut()
            .expect("checked conversation")
            .push(turn);
    }
}
