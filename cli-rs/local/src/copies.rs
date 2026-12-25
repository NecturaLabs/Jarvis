//! Copies of whole files between this computer and the user's files in Jarvis Web.
use std::{
    path::Path,
    sync::{LazyLock, atomic::AtomicBool},
};

use jarvis_contracts::FILES;
use serde_json::{Value, json};

use crate::{
    Error, Local, Mode, Result, action_hash,
    files::{Edit, size},
    shut::Shut,
    storage::{Dir, absent, split},
    trust,
};

/// The largest file that is copied, as on the server.
pub const LARGEST: usize = 50 * 1024 * 1024;
/// Names of keys and logins, which stay on the computer.
static KEYS: LazyLock<Shut> = LazyLock::new(|| {
    let files: Value = serde_json::from_str(FILES).expect("contracts/files.json is JSON");
    let names = files["names"]["credential"].as_array();
    let names = names.expect("contracts/files.json lists names");
    let names: Vec<_> = (names.iter().filter_map(Value::as_str))
        .map(str::to_owned)
        .collect();
    Shut::new(&names, &[]).expect("contracts/files.json holds patterns")
});

const TAKEN: &str = "There is a file with that name on this computer, and a copy never replaces one. Give another name in to.";

impl Local {
    fn may_copy(&self, cancel: &AtomicBool) -> Result<()> {
        self.check(cancel)?;
        if matches!(self.mode, Mode::Plan | Mode::ReadOnly | Mode::Invalid) {
            return Err(Error::new(
                "denied",
                "read_only",
                "This mode allows inspection only.",
            ));
        }
        Ok(())
    }

    /// What is in a file of this computer that the user wants in Jarvis Web.
    pub fn copy_out(
        &mut self,
        raw: &str,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> std::result::Result<Vec<u8>, Value> {
        self.taken_out(raw, cancel, approve).map_err(Error::value)
    }

    fn taken_out(
        &mut self,
        raw: &str,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Vec<u8>> {
        self.may_copy(cancel)?;
        let path = self.resolve(raw)?;
        if KEYS.holds(Path::new("/"), &path) {
            return Err(Error::denied(
                "This looks like a key, a token or a login, and those stay on this computer.",
            ));
        }
        self.target(&path, cancel, approve)?;
        let (parent, leaf) = split(&path)?;
        let folder = Dir::open(parent, false)?;
        let found = folder.metadata(leaf)?;
        if found.dir {
            return Err(Error::invalid(
                "This is a folder. Copy its files one by one, or pack it as a zip first.",
            ));
        }
        if found.size > LARGEST as u64 {
            return Err(Error::invalid(&format!(
                "This file has {}, and a copy may have {} at most.",
                size(found.size),
                size(LARGEST as u64)
            )));
        }
        Ok(folder.read(leaf, LARGEST)?.0)
    }

    /// Whether a copy may be put at this place, asked before anything is fetched.
    pub fn copy_fits(
        &mut self,
        raw: &str,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> std::result::Result<(), Value> {
        let mut fits = || {
            self.may_copy(cancel)?;
            let path = self.resolve(raw)?;
            if self.in_tool_results(&path) {
                return Err(Error::denied("Persisted tool outputs are read-only."));
            }
            self.target(&path, cancel, approve)?;
            let (parent, leaf) = split(&path)?;
            let folder = absent(Dir::open(parent, false))?;
            match folder
                .map(|folder| absent(folder.metadata(leaf)))
                .transpose()?
            {
                Some(Some(_)) => Err(Error::invalid(TAKEN)),
                _ => Ok(()),
            }
        };
        fits().map_err(Error::value)
    }

    /// Saves a file of Jarvis Web as a new file here. It is never run and never replaces one.
    pub fn copy_in(&mut self, raw: &str, data: Vec<u8>, cancel: &AtomicBool) -> Value {
        self.brought_in(raw, data, cancel)
            .unwrap_or_else(Error::value)
    }

    fn brought_in(&mut self, raw: &str, data: Vec<u8>, cancel: &AtomicBool) -> Result<Value> {
        self.may_copy(cancel)?;
        let path = self.resolve(raw)?;
        let label = self.label(&path);
        let chain = trust::chain(split(&path)?.0)?;
        let key = action_hash("workspace_copy", &json!({"to":label}));
        self.journal
            .begin("workspace_copy", &key, &label, None, Some(&data))?;
        let bytes = data.len();
        let edit = Edit {
            target: path.clone(),
            chain,
            before: None,
            after: data,
        };
        let done = edit.publish(self, cancel);
        let status = match &done {
            Ok(()) => "ok",
            Err(e) if e.category == "uncertain" => "uncertain",
            Err(_) => "failed",
        };
        let kept = self.journal.finish(status, &[], false);
        if let Err(e) = done {
            let taken = e.category == "stale" && path.symlink_metadata().is_ok();
            return Err(if taken { Error::invalid(TAKEN) } else { e });
        }
        kept.map_err(|_| Error::uncertain())?;
        mark_as_brought(&path);
        self.turn.actions += 1;
        Ok(json!({"ok":true,"path":label,"bytes":bytes,"acted":true,"changes":1,"changed":[label]}))
    }
}

/// Windows then asks before it runs or opens what came from elsewhere, as after a download.
#[cfg(windows)]
fn mark_as_brought(path: &Path) {
    let mut stream = path.as_os_str().to_owned();
    stream.push(":Zone.Identifier");
    // A drive without such streams, a memory card, has no place for it.
    let _ = std::fs::write(stream, "[ZoneTransfer]\r\nZoneId=3\r\n");
}
#[cfg(not(windows))]
fn mark_as_brought(_: &Path) {}
