use crate::storage::{self, Dir, Identity, absent, invalid};
use crate::{Error, Local, Result};
use serde_json::{Value, json};
use std::collections::BTreeSet;
use std::io;
use std::path::{Component, Path, PathBuf};

const TRUST: &str = "trusted-folders.json";

pub(crate) fn absolute(path: &Path) -> io::Result<PathBuf> {
    let mut out = PathBuf::new();
    for part in std::path::absolute(path)?.components() {
        match part {
            Component::ParentDir => {
                if !out.pop() {
                    return Err(invalid());
                }
            }
            Component::CurDir => {}
            p => out.push(p),
        }
    }
    Ok(out)
}

pub fn canonical(path: &Path) -> io::Result<PathBuf> {
    let path = path.canonicalize()?;
    #[cfg(windows)]
    let path = {
        let raw = path.to_str().ok_or_else(invalid)?;
        let plain = raw.strip_prefix(r"\\?\").unwrap_or(raw);
        if plain.as_bytes().get(1) != Some(&b':') {
            return Err(invalid());
        }
        PathBuf::from(plain)
    };
    if path.to_str().is_none() {
        return Err(invalid());
    }
    Ok(path)
}

fn folders(state: &Path) -> io::Result<BTreeSet<String>> {
    let Some((bytes, _)) = absent(storage::read(&absolute(state)?.join(TRUST), 1 << 20))? else {
        return Ok(BTreeSet::new());
    };
    let raw: Value = serde_json::from_slice(&bytes).map_err(|_| invalid())?;
    Ok(raw["folders"]
        .as_array()
        .ok_or_else(invalid)?
        .iter()
        .filter_map(Value::as_str)
        .filter(|p| Path::new(p).is_absolute() && !p.contains('\0'))
        .map(String::from)
        .collect())
}

pub fn trusted_paths(state: &Path) -> std::result::Result<Vec<String>, String> {
    folders(state)
        .map(|v| v.into_iter().collect())
        .map_err(|_| "Cannot read trusted folders.".into())
}

pub fn is_trusted(folder: &Path, state: &Path) -> bool {
    canonical(folder).is_ok_and(|root| stored(&root, state))
}

fn stored(root: &Path, state: &Path) -> bool {
    folders(state).is_ok_and(|v| root.to_str().is_some_and(|s| v.contains(s)))
}

fn update(path: &str, state: &Path, add: bool) -> io::Result<bool> {
    let state = absolute(state)?;
    let dir = Dir::open(&state, true)?;
    let _lock = dir.lease("trusted-folders.lock")?;
    let mut set = folders(&state)?;
    let changed = if add {
        set.insert(path.to_owned())
    } else {
        set.remove(path)
    };
    if changed {
        dir.restrict()?;
        let mut data = serde_json::to_vec_pretty(&json!({"folders":set}))?;
        data.push(b'\n');
        dir.private(TRUST, &data)?;
    }
    Ok(changed)
}

/// Call only after an explicit decision by the user to trust this exact folder.
pub fn trust(folder: &Path, state: &Path) -> std::result::Result<String, String> {
    let root = canonical(folder).map_err(|_| "Invalid project folder.")?;
    Dir::open(&root, false).map_err(|_| "Invalid project folder.")?;
    let path = root.to_str().ok_or("Invalid project name.")?;
    update(path, state, true).map_err(|_| "Cannot save trusted folders.")?;
    Ok(path.to_owned())
}

pub fn untrust(folder: &Path, state: &Path) -> std::result::Result<bool, String> {
    let root = canonical(folder)
        .or_else(|_| absolute(folder))
        .map_err(|_| "Invalid project folder.")?;
    update(root.to_str().ok_or("Invalid project name.")?, state, false)
        .map_err(|_| "Cannot save trusted folders.".into())
}

pub fn reserved(path: &Path) -> bool {
    path.iter().any(|name| {
        let Some(name) = name.to_str() else {
            return true;
        };
        let part = name.trim_end_matches([' ', '.']).to_lowercase();
        part.ends_with(".instructions.md")
            || matches!(
                part.as_str(),
                "agents.md"
                    | "agents.override.md"
                    | "claude.md"
                    | "claude.local.md"
                    | "gemini.md"
                    | "copilot-instructions.md"
                    | ".agent"
                    | ".agents"
                    | ".aider"
                    | ".copilot"
                    | ".roo"
                    | ".continue"
                    | ".claude"
                    | ".codex"
                    | ".gemini"
                    | ".cursor"
                    | ".cursorrules"
                    | ".windsurf"
                    | ".windsurfrules"
                    | ".aider.conf.yml"
                    | ".opencode"
                    | ".clinerules"
                    | ".jarvis"
            )
    })
}

fn env_path(name: &str) -> Option<PathBuf> {
    std::env::var_os(name)
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
}

pub(crate) fn homes() -> (Option<PathBuf>, Option<PathBuf>) {
    let home = std::env::home_dir();
    #[cfg(windows)]
    let (config, state) = (
        env_path("APPDATA").or_else(|| home.as_ref().map(|p| p.join("AppData").join("Roaming"))),
        env_path("LOCALAPPDATA").or_else(|| home.map(|p| p.join("AppData").join("Local"))),
    );
    #[cfg(target_os = "macos")]
    let (config, state) = {
        let base = home.map(|p| p.join("Library").join("Application Support"));
        (base.clone(), base)
    };
    #[cfg(not(any(windows, target_os = "macos")))]
    let (config, state) = (
        home.as_ref().map(|p| p.join(".config")),
        home.map(|p| p.join(".local").join("state")),
    );
    (
        env_path("XDG_CONFIG_HOME").or(config),
        env_path("XDG_STATE_HOME").or(state),
    )
}

pub(crate) fn protected_dirs(state: &Path, root: &Path) -> Vec<PathBuf> {
    let mut dirs = Vec::new();
    let (config, base) = homes();
    for parent in [config, base].into_iter().flatten() {
        for app in ["jarvis", "jarvis-host"] {
            let dir = parent.join(app);
            if let Ok(real) = canonical(&dir) {
                dirs.push(real);
            }
            dirs.push(dir);
        }
    }
    if root.starts_with(state) {
        for name in [
            "sessions",
            TRUST,
            "trusted-folders.lock",
            "audit.jsonl",
            "tester-auth.json",
            "sessions.lock",
            "auth.lock",
            "AGENTS.md",
        ] {
            dirs.push(state.join(name));
        }
    } else {
        dirs.push(state.to_path_buf());
    }
    dirs
}

pub(crate) fn valid_name(name: &str) -> bool {
    #[cfg(windows)]
    {
        let stem = name
            .split('.')
            .next()
            .unwrap_or_default()
            .to_ascii_uppercase();
        if name.contains([':', '~'])
            || name.ends_with([' ', '.'])
            || matches!(
                stem.as_str(),
                "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
            )
            || (stem.starts_with("COM") || stem.starts_with("LPT")) && stem.len() == 4
        {
            return false;
        }
    }
    !name.is_empty() && !name.contains('\0')
}

pub(crate) fn under(path: &Path, dir: &Path) -> bool {
    #[cfg(any(windows, target_os = "macos"))]
    {
        Path::new(&path.to_string_lossy().to_lowercase())
            .starts_with(dir.to_string_lossy().to_lowercase())
    }
    #[cfg(not(any(windows, target_os = "macos")))]
    {
        path.starts_with(dir)
    }
}

pub(crate) fn chain(path: &Path) -> io::Result<Vec<Identity>> {
    let mut identities = vec![];
    for dir in path.ancestors().collect::<Vec<_>>().into_iter().rev() {
        let Some(held) = absent(Dir::open(dir, false))? else {
            break;
        };
        identities.push(held.identity()?);
    }
    Ok(identities)
}

impl Local {
    pub fn trusted(&self) -> bool {
        self.bound() && stored(&self.root, &self.state)
    }
    fn bound(&self) -> bool {
        Dir::open(&self.root, false)
            .and_then(|d| d.identity())
            .is_ok_and(|i| i == self.identity)
    }
    pub fn allowed(&self) -> bool {
        self.bound() && (self.mode.automatic() && !self.editor || stored(&self.root, &self.state))
    }
    pub(crate) fn protected(&self, path: &Path) -> bool {
        reserved(path)
            || self.protected.iter().any(|dir| under(path, dir))
            || self.shut.holds(&self.root, path)
    }
    pub(crate) fn label(&self, path: &Path) -> String {
        let rel = path.strip_prefix(&self.root).unwrap_or(path);
        let s = rel.to_string_lossy();
        if s.is_empty() {
            return ".".to_owned();
        }
        #[cfg(windows)]
        return s.replace('\\', "/");
        #[cfg(unix)]
        s.into_owned()
    }
    fn normalize_platform_alias(path: &Path) -> PathBuf {
        #[cfg(target_os = "macos")]
        {
            for alias in ["/tmp", "/var", "/etc"] {
                if let Ok(rest) = path.strip_prefix(alias) {
                    return Path::new("/private")
                        .join(alias.trim_start_matches('/'))
                        .join(rest);
                }
            }
        }
        path.to_path_buf()
    }
    pub(crate) fn in_scratch(&self, path: &Path) -> bool {
        let Some((dir, expected)) = &self.scratch else {
            return false;
        };
        let normalized = Self::normalize_platform_alias(path);
        let lexical = under(&normalized, dir)
            && Dir::open(dir, false)
                .and_then(|d| d.identity())
                .is_ok_and(|cur| cur == *expected);
        if lexical {
            return true;
        }
        normalized
            .ancestors()
            .any(|anc| Dir::open(anc, false).and_then(|d| d.identity()).ok() == Some(*expected))
    }
    pub(crate) fn in_tool_results(&self, path: &Path) -> bool {
        let Some((dir, _)) = &self.scratch else {
            return false;
        };
        if !self.in_scratch(path) {
            return false;
        }
        let normalized = Self::normalize_platform_alias(path);
        let results_dir = dir.join(crate::scratch::TOOL_RESULTS);
        if under(&normalized, &results_dir) {
            return true;
        }
        let Ok(expected_results) = Dir::open(&results_dir, false).and_then(|d| d.identity()) else {
            return false;
        };
        normalized.ancestors().any(|anc| {
            Dir::open(anc, false).and_then(|d| d.identity()).ok() == Some(expected_results)
        })
    }
    pub(crate) fn resolve(&self, raw: &str) -> Result<PathBuf> {
        let path = Path::new(raw.trim());
        if path.as_os_str().is_empty()
            || reserved(path)
            || path
                .components()
                .any(|c| matches!(c,Component::Normal(p) if !p.to_str().is_some_and(valid_name)))
        {
            return Err(Error::invalid(
                "Choose a local path outside agent configuration.",
            ));
        }
        let scratch_candidate = path.is_absolute()
            && !path.components().any(|c| matches!(c, Component::ParentDir))
            && absolute(path).is_ok_and(|candidate| self.in_scratch(&candidate));
        if self.editor
            && !scratch_candidate
            && (path.has_root()
                || path
                    .components()
                    .any(|c| matches!(c, Component::Prefix(_) | Component::ParentDir)))
        {
            return Err(Error::invalid(
                "Paths must stay inside the editor workspace.",
            ));
        }
        #[cfg(windows)]
        if path.has_root() != path.is_absolute()
            || matches!(path.components().next(),Some(Component::Prefix(p)) if !matches!(p.kind(),std::path::Prefix::Disk(_))||!path.is_absolute())
        {
            return Err(Error::invalid("Use a full local path with a drive letter."));
        }
        let path = absolute(&self.root.join(path))?;
        if self.shut.holds(&self.root, &path) {
            return Err(Error::invalid(
                "The user's settings keep this file or folder shut (files.deny).",
            ));
        }
        if self.protected(&path) {
            return Err(Error::invalid(
                "Agent configuration and private state are unavailable.",
            ));
        }
        Ok(path)
    }
    pub(crate) fn target(
        &mut self,
        path: &Path,
        cancel: &std::sync::atomic::AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<()> {
        // An outside grant is independent of both edit and command approval.
        if path.starts_with(&self.root) || self.mode.automatic() && !self.editor {
            return Ok(());
        }
        if self.editor {
            return Err(Error::denied("Outside the editor workspace."));
        }
        for (scope, id) in &self.directories {
            if path.starts_with(scope)
                && Dir::open(scope, false)
                    .and_then(|d| d.identity())
                    .is_ok_and(|current| current == *id)
            {
                return Ok(());
            }
        }
        let scope = if Dir::open(path, false).is_ok() {
            path
        } else {
            path.parent().ok_or_else(storage::invalid)?
        };
        let before = chain(scope)?;
        let response = approve(
            json!({"kind":"path","text":format!("Access {path:?} outside the project? Session folder {scope:?}."),"path":path,"directory":scope,"choices":["once","session","deny"]}),
        );
        if !matches!(&*response, "once" | "session") {
            return Err(Error::denied("Local path access declined."));
        }
        self.check(cancel)?;
        if chain(scope)? != before {
            return Err(Error::stale());
        }
        if response == "session"
            && let Some(dir) = absent(Dir::open(scope, false))?
        {
            self.directories
                .insert(scope.to_path_buf(), dir.identity()?);
        }
        Ok(())
    }
}

/// Mask credential-shaped path components when displaying the trust list.
/// Approval always shows the exact target, separately from this display label.
pub fn display_folder(raw: &str) -> String {
    use regex::Regex;
    use std::sync::LazyLock;
    static SECRET: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(
        r"(?ix)(?:\b(?:[\w-]*token|api[_-]?key|password|secret)=)[^/\\]+|(?:gh[pousr]_|github_pat_|sk-|xox[abprs]-)[a-z0-9_-]{10,}|A[KS]IA[0-9A-Z]{16}|eyJ[a-z0-9_-]{8,}\.eyJ[a-z0-9_-]{8,}\.[a-z0-9_-]{8,}|\bbearer\s+[a-z0-9._~+/-]{16,}=*|[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s/@]+@|(?s:-----BEGIN[A-Z0-9 ]*PRIVATE\ KEY-----.*)"
    ).unwrap()
    });
    let masked = SECRET.replace_all(raw, "[redacted]");
    if masked.chars().any(char::is_control) {
        format!("{masked:?}")
    } else {
        masked.into_owned()
    }
}
