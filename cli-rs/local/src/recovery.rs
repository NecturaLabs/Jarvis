//! Private, bounded write-ahead receipts. A missing final receipt never permits a replay.
use crate::storage::{self, Dir, absent};
use crate::{Error, Local, Result, digest, now, valid_digest};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

const MAX_STATE: usize = 512 * 1024;
const MAX_BYTES: usize = 16 * 1024 * 1024;
const MAX_AGE: f64 = 86400.0;
const TASK: &str = "task.json";

#[derive(Serialize, Deserialize, Clone)]
struct Undo {
    path: String,
    before: String,
    after: String,
    at: f64,
    status: String,
}

impl Undo {
    fn pending(&self) -> bool {
        matches!(&*self.status, "pending" | "uncertain")
    }
    fn valid(&self) -> bool {
        self.status == "ok" && valid_digest(&self.before) && valid_digest(&self.after)
    }
}

#[derive(Serialize, Deserialize, Clone)]
struct Action {
    op: String,
    key: String,
    #[serde(flatten)]
    item: Undo,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    changed: Vec<String>,
    #[serde(default)]
    incomplete: bool,
}

#[derive(Serialize, Deserialize, Clone)]
struct Ledger {
    version: u8,
    project: String,
    /// The same project by what lasts of its folder's identity. An older record has none.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    folder: String,
    actions: Vec<Action>,
    checks: BTreeMap<String, Value>,
    snapshot: serde_json::Map<String, Value>,
    #[serde(default)]
    recovering: bool,
    #[serde(default)]
    recorded: BTreeSet<String>,
    #[serde(default)]
    undo: BTreeMap<String, Undo>,
}

pub(crate) struct Journal {
    path: PathBuf,
    saved: Option<String>,
    data: Ledger,
}

fn full() -> Error {
    Error::blocked(
        "recovery_full",
        "Recovery record is full. No more receipts can be retired safely.",
    )
}
fn unavailable() -> Error {
    Error::blocked(
        "recovery_unavailable",
        "Check project access and local recovery storage.",
    )
}
fn session_name(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
        && crate::trust::valid_name(s)
}

fn prune(parent: &Path) {
    let Ok(storage) = Dir::open(parent, false) else {
        return;
    };
    let _ = storage.visit(|session| {
        if let Some(name) = session.filter(|s| session_name(s))
            && let Ok(dir) = Dir::open(&parent.join(name), false)
        {
            let _ = dir.visit(|entry| {
                if let Some(file) = entry.filter(|s| *s == TASK || valid_digest(s))
                    && let Ok(i) = dir.metadata(file)
                    && i.regular
                    && i.single
                    && i.modified < now() - MAX_AGE
                {
                    let _ = dir.remove(file);
                }
                true
            });
        }
        true
    });
}

impl Ledger {
    fn validate(&self, project: &str, folder: &str) -> bool {
        matches!(self.version, 1 | 2)
            && (self.project == project || self.folder == folder)
            && self.actions.len() <= 128
            && self.checks.len() <= 64
            && self.recorded.iter().all(|s| valid_digest(s))
            && self.undo.iter().all(|(k, v)| v.path == *k && v.valid())
            && self.actions.iter().all(|a| {
                let i = &a.item;
                (i.pending() || matches!(&*i.status, "ok" | "failed" | "withheld"))
                    && (i.before.is_empty() || valid_digest(&i.before))
                    && (i.after.is_empty() || valid_digest(&i.after))
                    && (!i.pending() || a.op != "write_file" || !i.path.is_empty())
            })
            && self.checks.values().all(|c| {
                matches!(
                    c["kind"].as_str(),
                    Some("exit" | "shell" | "rendered" | "behavior")
                ) && matches!(
                    c["status"].as_str(),
                    Some("verified" | "unverified" | "blocked" | "failed")
                )
            })
    }

    fn compact(&mut self) {
        let mut recent = Vec::new();
        let last = self.actions.pop();
        for action in self.actions.drain(..) {
            if action.item.pending() {
                recent.push(action);
            } else if action.item.status == "ok" {
                self.recorded.insert(digest(action.key));
                let path = action.item.path.clone();
                self.undo.remove(&path);
                if action.item.valid() {
                    self.undo.insert(path, action.item);
                }
            }
        }
        if let Some(last) = last {
            if last.item.status == "ok" {
                self.undo.remove(&last.item.path);
            }
            recent.push(last);
        }
        self.actions = recent;
    }

    /// Lets go of the undo of the file changed longest ago. False: there is none.
    fn forget_oldest(&mut self) -> bool {
        let oldest = (self.undo.iter())
            .min_by(|a, b| a.1.at.total_cmp(&b.1.at))
            .map(|(path, _)| path.clone());
        oldest.is_some_and(|path| self.undo.remove(&path).is_some())
    }

    fn blobs(&self) -> BTreeSet<String> {
        self.actions
            .iter()
            .map(|a| &a.item)
            .chain(self.undo.values())
            .filter(|i| !i.before.is_empty())
            .map(|i| i.before.clone())
            .collect()
    }
}

impl Journal {
    pub fn load(
        state: &Path,
        session: &str,
        project: String,
        folder: String,
    ) -> std::result::Result<Self, String> {
        if !session_name(session) {
            return Err("Invalid local session.".into());
        }
        let base = state.join("sessions").join("recovery");
        prune(&base);
        let path = base.join(session);
        let bytes = absent(storage::read(&path.join(TASK), MAX_STATE))
            .map_err(|_| "Unsafe recovery storage.")?
            .map(|(b, _)| b);
        let mut data = if let Some(raw) = &bytes {
            let raw: Value = serde_json::from_slice(raw).map_err(|_| "Invalid recovery record.")?;
            if raw["version"] == 2 && (!raw["recorded"].is_array() || !raw["undo"].is_object()) {
                return Err("Invalid recovery history.".into());
            }
            let mut data: Ledger =
                serde_json::from_value(raw).map_err(|_| "Invalid recovery record.")?;
            if !data.validate(&project, &folder) {
                return Err(
                    "Invalid recovery record or different project. Start a new session.".into(),
                );
            }
            (data.project, data.folder) = (project, folder);
            if data.version == 1 {
                data.undo.clear();
                data.recorded.clear();
                data.version = 2;
            }
            data.recovering |=
                !data.snapshot.is_empty() || data.actions.iter().any(|a| a.item.pending());
            data
        } else {
            Ledger {
                version: 2,
                project,
                folder,
                actions: vec![],
                checks: BTreeMap::new(),
                snapshot: Default::default(),
                recovering: false,
                recorded: BTreeSet::new(),
                undo: BTreeMap::new(),
            }
        };
        for check in data.checks.values_mut() {
            invalidate(check);
        }
        Ok(Self {
            path,
            saved: bytes.map(digest),
            data,
        })
    }

    pub fn ready(&self, key: Option<&str>, _path: &str) -> Result<()> {
        if let Some(key) = key
            && self.data.recovering
            && (self.data.recorded.contains(&digest(key))
                || self
                    .data
                    .actions
                    .iter()
                    .any(|a| a.item.status == "ok" && a.key == key))
        {
            return Err(Error::blocked(
                "already_recorded",
                "Already recorded. Inspect the current result instead of repeating it.",
            ));
        }
        if self
            .data
            .actions
            .iter()
            .filter(|a| a.item.pending())
            .count()
            >= 128
        {
            return Err(full());
        }
        Ok(())
    }

    fn save(&mut self, blob: Option<&[u8]>) -> Result<()> {
        let dir = Dir::open(&self.path, true).map_err(|_| unavailable())?;
        let _lock = dir.lease("task.lock").map_err(|_| unavailable())?;
        let current = absent(dir.read(TASK, MAX_STATE))
            .map_err(|_| unavailable())?
            .map(|(bytes, _)| digest(bytes));
        if current != self.saved {
            return Err(unavailable());
        }
        let mut proposed = self.data.clone();
        let mut used = 0;
        let mut stored = BTreeMap::new();
        let mut bad = false;
        dir.visit(|name| {
            if let Some(name) = name.filter(|s| valid_digest(s)) {
                match dir.metadata(name) {
                    Ok(i) if i.regular && i.single && i.size <= MAX_BYTES as u64 => {
                        stored.insert(name.to_owned(), i.size as usize);
                        used += i.size as usize;
                    }
                    _ => bad = true,
                }
            }
            !bad
        })
        .map_err(|_| unavailable())?;
        if bad {
            return Err(unavailable());
        }
        let extra = blob
            .filter(|b| !stored.contains_key(&digest(b)))
            .map_or(0, <[u8]>::len);
        let mut encoded = serde_json::to_vec(&proposed).map_err(|_| unavailable())?;
        let mut remove = vec![];
        if proposed.actions.len() > 128
            || encoded.len() > MAX_STATE
            || used + MAX_STATE + extra > MAX_BYTES
        {
            proposed.compact();
            loop {
                let keep = proposed.blobs();
                stored.retain(|key, size| {
                    let kept = keep.contains(key);
                    if !kept {
                        used -= *size;
                        remove.push(key.clone());
                    }
                    kept
                });
                // An old text to go back to is worth less than the next change.
                if used + MAX_STATE + extra <= MAX_BYTES || !proposed.forget_oldest() {
                    break;
                }
            }
            encoded = serde_json::to_vec(&proposed).map_err(|_| unavailable())?;
            if proposed.actions.len() > 128
                || encoded.len() > MAX_STATE
                || used + MAX_STATE + extra > MAX_BYTES
            {
                return Err(full());
            }
        }
        if let Some(bytes) = blob {
            dir.private(&digest(bytes), bytes)
                .map_err(|_| unavailable())?;
        }
        dir.private(TASK, &encoded).map_err(|_| unavailable())?;
        self.data = proposed;
        self.saved = Some(digest(encoded));
        for name in remove {
            let _ = dir.remove(&name);
        }
        Ok(())
    }

    pub fn begin(
        &mut self,
        op: &str,
        key: &str,
        path: &str,
        before: Option<&[u8]>,
        after: Option<&[u8]>,
    ) -> Result<()> {
        self.ready(Some(key), path)?;
        let previous = self.data.clone();
        // A crash can also happen after the tool finishes but before the reply.
        self.data
            .snapshot
            .insert("active".into(), Value::Bool(true));
        if op == "write_file" {
            self.observe(key, "behavior", "unverified", "not checked", "");
        }
        self.invalidate();
        self.data.actions.push(Action {
            op: op.into(),
            key: key.into(),
            changed: vec![],
            incomplete: false,
            item: Undo {
                path: path.into(),
                status: "pending".into(),
                at: now(),
                before: before.map(digest).unwrap_or_default(),
                after: after.map(digest).unwrap_or_default(),
            },
        });
        if let Err(e) = self.save(before) {
            self.data = previous;
            return Err(e);
        }
        Ok(())
    }

    pub fn finish(&mut self, status: &str, changed: &[String], incomplete: bool) -> Result<()> {
        let action = self.data.actions.last_mut().ok_or_else(unavailable)?;
        action.item.status = status.into();
        action.changed = changed.iter().take(50).cloned().collect();
        action.incomplete = incomplete;
        if self.save(None).is_err() {
            self.invalidate();
            self.data.actions.last_mut().unwrap().item.status = "uncertain".into();
            return Err(Error::blocked(
                "receipt_failed",
                "Could not record the outcome. Inspect possible changes before continuing.",
            ));
        }
        Ok(())
    }

    pub fn restore(&self, path: &str, current: &[u8]) -> Result<Vec<u8>> {
        let missing =
            || Error::invalid("No matching preimage. Read the current file and review the change.");
        let candidate = self
            .data
            .actions
            .iter()
            .rev()
            .map(|a| &a.item)
            .find(|i| i.path == path && !matches!(&*i.status, "failed" | "withheld"))
            .or_else(|| self.data.undo.get(path))
            .ok_or_else(missing)?;
        if !candidate.valid()
            || candidate.after != digest(current)
            || !(0.0..MAX_AGE).contains(&(now() - candidate.at))
        {
            return Err(missing());
        }
        let bytes = storage::read(&self.path.join(&candidate.before), crate::EDIT)
            .map_err(|_| missing())?
            .0;
        if digest(&bytes) != candidate.before {
            return Err(missing());
        }
        Ok(bytes)
    }

    pub fn invalidate(&mut self) {
        for row in self.data.checks.values_mut() {
            invalidate(row);
        }
    }

    pub fn observe(&mut self, key: &str, kind: &str, status: &str, actual: &str, source: &str) {
        let checks = &mut self.data.checks;
        if let Some(previous) = checks.get_mut(key)
            && previous["status"] == "failed"
            && status == "blocked"
        {
            previous["retest"] = json!("blocked");
        } else if checks.contains_key(key) || checks.len() < 64 {
            checks.insert(
                key.into(),
                json!({"kind":kind,"status":status,"actual":actual,
                "expected":if kind=="exit"{"0"}else{"match"},"source":source,
                "build":"","environment":"local","scope":kind,"evidence":key}),
            );
        }
    }
    pub fn blocked(&mut self, key: &str) -> Result<()> {
        self.observe(key, "exit", "blocked", "not started", "");
        self.save(None)
    }
    pub fn checks(&self) -> Vec<&Value> {
        self.data.checks.values().collect()
    }
    pub fn go_on(&mut self, recovering: bool) {
        self.data.recovering = recovering;
    }
    pub fn recovering(&self) -> bool {
        self.data.recovering
    }
}

fn invalidate(row: &mut Value) {
    if row["status"] == "verified" {
        row["status"] = json!("unverified");
    }
}

impl Local {
    pub(crate) fn reconcile(&mut self) {
        if !self.allowed() {
            return;
        }
        for idx in 0..self.journal.data.actions.len() {
            let row = &self.journal.data.actions[idx];
            if row.op != "write_file" || row.item.status != "pending" {
                continue;
            }
            let rel = Path::new(&row.item.path);
            if rel.is_absolute()
                || rel
                    .components()
                    .any(|p| !matches!(p, std::path::Component::Normal(_)))
            {
                continue;
            }
            if let Ok(path) = self.resolve(&row.item.path)
                && path.starts_with(&self.root)
                && let Ok((bytes, _)) = storage::read(&path, crate::EDIT)
                && digest(bytes) == row.item.after
                && self.allowed()
            {
                self.journal.data.actions[idx].item.status = "ok".into();
            }
        }
    }

    /// Persist a turn boundary. Unconfirmed actions survive even a successful turn.
    pub fn finish_turn(&mut self, interrupted: bool) -> std::result::Result<(), String> {
        if interrupted {
            self.journal.invalidate();
        } else {
            self.refresh_checks();
            self.journal.data.snapshot.clear();
        }
        self.journal.data.recovering = interrupted;
        self.journal.save(None).map_err(|e| e.text)
    }

    pub fn recovery(&self) -> Value {
        let data = &self.journal.data;
        let count = |status: &str| {
            data.actions
                .iter()
                .filter(|a| a.item.status == status)
                .count()
        };
        let pending = count("pending");
        let uncertain = count("uncertain");
        let mut summary = Vec::new();
        for a in data
            .actions
            .iter()
            .skip(data.actions.len().saturating_sub(6))
        {
            let label = match a.op.as_str() {
                "write_file" => "write_file",
                "run_command" => "run_command",
                _ => "action",
            };
            summary.push(format!("{label} {}", a.item.status));
        }
        for row in data.checks.values() {
            summary.push(format!(
                "{} {}",
                row["kind"].as_str().unwrap_or_default(),
                row["status"].as_str().unwrap_or_default()
            ));
        }
        json!({"pending":pending,"uncertain":uncertain,"unresolved":pending+uncertain,
            "recovering":data.recovering,"actions":data.actions.len(),"summary":summary.join(", "),"checks":self.journal.checks()})
    }

    pub fn interrupted_changes(&self) -> String {
        for action in self.journal.data.actions.iter().rev() {
            if action.op != "run_command" || !action.item.pending() {
                continue;
            }
            if !action.changed.is_empty() {
                let current = self.inventory(&std::sync::atomic::AtomicBool::new(false));
                let present = action
                    .changed
                    .iter()
                    .filter(|path| current.files.contains_key(*path))
                    .count();
                let partial = current.incomplete || action.incomplete;
                let tail = if partial {
                    "The scan was incomplete."
                } else {
                    "Verify the contents before acting."
                };
                return format!(
                    "Interrupted command changed {} observed paths. {present} still appear in the project scan. {tail}",
                    action.changed.len()
                );
            }
            break;
        }
        "Inspect the project for partial changes. The previous result may be incomplete.".into()
    }
}
