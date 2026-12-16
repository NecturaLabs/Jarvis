//! Platform interaction is initiated by a user gesture. Only project file
//! names are discovered here. The core validates and opens media files.
use crate::text::{clean, web_url};
use serde_json::Value;
use std::{
    path::Path,
    sync::mpsc::{self, Receiver},
    thread,
    time::{Duration, Instant},
};

pub(crate) enum Local {
    Text(String),
    Media(Value, bool, usize),
    Notice(String),
    Files(String, Vec<String>),
}
#[derive(Default)]
pub(crate) struct Tasks {
    pending: Vec<Receiver<Local>>,
    pub files: Vec<String>,
    cached: Option<(String, Instant)>,
}

impl Tasks {
    pub fn add(&mut self, task: impl FnOnce() -> Local + Send + 'static) {
        if self.pending.len() >= 4 {
            return;
        }
        let (tx, rx) = mpsc::channel();
        thread::spawn(move || {
            let _ = tx.send(task());
        });
        self.pending.push(rx);
    }
    pub fn poll(&mut self) -> Vec<Local> {
        let mut ready = vec![];
        self.pending.retain(|rx| match rx.try_recv() {
            Ok(event) => {
                ready.push(event);
                false
            }
            Err(mpsc::TryRecvError::Empty) => true,
            Err(mpsc::TryRecvError::Disconnected) => false,
        });
        ready
    }
    pub fn complete(&mut self, folder: &str) {
        if self
            .cached
            .as_ref()
            .is_some_and(|(name, now)| name == folder && now.elapsed() < Duration::from_secs(5))
        {
            return;
        }
        if self.cached.as_ref().is_some_and(|(name, _)| name != folder) {
            self.files.clear();
        }
        self.cached = Some((folder.to_owned(), Instant::now()));
        let dir = folder.to_owned();
        self.add(move || {
            let found = files(Path::new(&dir));
            Local::Files(dir, found)
        });
    }
}

fn reserved(name: &str) -> bool {
    let name = name.trim_end_matches([' ', '.']).to_lowercase();
    matches!(
        name.as_str(),
        ".git"
            | ".hg"
            | ".svn"
            | ".venv"
            | "venv"
            | "node_modules"
            | "target"
            | "__pycache__"
            | ".mypy_cache"
            | ".ruff_cache"
            | "agents.md"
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
    ) || name.ends_with(".instructions.md")
}

pub(crate) fn files(root: &Path) -> Vec<String> {
    if !root.is_absolute() || root.is_symlink() {
        return vec![];
    }
    let mut builder = ignore::WalkBuilder::new(root);
    builder
        .standard_filters(false)
        .parents(false)
        .git_ignore(true)
        .require_git(false)
        .follow_links(false)
        .max_depth(Some(7))
        .sort_by_file_name(|a, b| a.cmp(b))
        .filter_entry(|e| e.depth() == 0 || !reserved(&e.file_name().to_string_lossy()));
    builder
        .build()
        .filter_map(|entry| {
            let entry = entry.ok()?;
            if !entry.file_type()?.is_file() {
                return None;
            }
            let text = entry
                .path()
                .strip_prefix(root)
                .ok()?
                .to_str()?
                .replace(std::path::MAIN_SEPARATOR, "/");
            (clean(&text) == text && !text.contains(['\n', '\t'])).then_some(text)
        })
        .take(500)
        .collect()
}

pub(crate) fn launch(link: &str) -> bool {
    let Some(url) = web_url(link) else {
        return false;
    };
    #[cfg(windows)]
    {
        open::that_detached(url.as_str()).is_ok()
    }
    #[cfg(not(windows))]
    {
        use std::process::{Command, Stdio};
        let program = if cfg!(target_os = "macos") {
            "/usr/bin/open"
        } else {
            "/usr/bin/xdg-open"
        };
        if let Ok(mut process) = Command::new(program)
            .arg(url.as_str())
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()
        {
            thread::spawn(move || {
                let _ = process.wait();
            });
            true
        } else {
            false
        }
    }
}

pub(crate) fn copy(text: String) -> Local {
    #[cfg(windows)]
    let ok = clipboard_win::set_clipboard_string(&text).is_ok();
    #[cfg(not(windows))]
    let ok = {
        let cmd: &[&str] = if cfg!(target_os = "macos") {
            &["/usr/bin/pbcopy"]
        } else if std::env::var_os("WAYLAND_DISPLAY").is_some() {
            &["/usr/bin/wl-copy", "--type", "text/plain;charset=utf-8"]
        } else {
            &["/usr/bin/xclip", "-selection", "clipboard"]
        };
        transfer(cmd, Some(text.as_bytes()), 0).is_ok()
    };
    Local::Notice(if ok {
        format!("Copied {} chars to clipboard", text.chars().count())
    } else {
        "Clipboard unavailable · Shift+drag to select".into()
    })
}

#[cfg(not(windows))]
fn transfer(command: &[&str], input: Option<&[u8]>, max: usize) -> std::io::Result<Vec<u8>> {
    use std::{
        io::{Error, Read, Write},
        process::{Command, Stdio},
    };
    let mut child = Command::new(command[0])
        .args(&command[1..])
        .stdin(if input.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(if max > 0 {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stderr(Stdio::null())
        .spawn()?;
    let stdin = child.stdin.take();
    let stdout = child.stdout.take();
    let (tx, rx) = mpsc::channel();
    let bytes = input.map(Vec::from);
    thread::spawn(move || {
        let result = (|| {
            if let (Some(mut pipe), Some(data)) = (stdin, bytes) {
                pipe.write_all(&data)?;
            }
            let mut buf = vec![];
            if let Some(pipe) = stdout {
                pipe.take(max as u64 + 1).read_to_end(&mut buf)?;
            }
            Ok::<_, Error>(buf)
        })();
        let _ = tx.send(result);
    });
    let start = Instant::now();
    let result = rx.recv_timeout(Duration::from_secs(2));
    if let Ok(Ok(data)) = result
        && data.len() <= max
    {
        while start.elapsed() < Duration::from_secs(2) {
            if let Some(status) = child.try_wait()? {
                if status.success() {
                    return Ok(data);
                }
                break;
            }
            thread::sleep(Duration::from_millis(10));
        }
    }
    let _ = child.kill();
    let _ = child.wait();
    Err(Error::other("Clipboard unavailable"))
}

#[cfg(target_os = "linux")]
fn read_clipboard() -> Option<Local> {
    use base64::{Engine, engine::general_purpose::STANDARD};
    let (query, mut read) = if std::env::var_os("WAYLAND_DISPLAY").is_some() {
        (
            vec!["/usr/bin/wl-paste", "--list-types"],
            vec!["/usr/bin/wl-paste", "--no-newline", "--type"],
        )
    } else {
        let read = vec![
            "/usr/bin/xclip",
            "-selection",
            "clipboard",
            "-out",
            "-target",
        ];
        let mut query = read.clone();
        query.push("TARGETS");
        (query, read)
    };
    let formats = String::from_utf8(transfer(&query, None, 16384).ok()?).ok()?;
    let mime = [
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "image/bmp",
        "video/mp4",
        "video/webm",
        "video/quicktime",
        "video/x-matroska",
        "text/uri-list",
        "text/plain;charset=utf-8",
        "UTF8_STRING",
        "text/plain",
    ]
    .into_iter()
    .find(|mime| formats.lines().any(|s| s == *mime))?;
    read.push(mime);
    let limit = if mime.starts_with("image/") { 20 } else { 64 };
    let bytes = transfer(&read, None, limit * 1024 * 1024).ok()?;
    if mime.starts_with("image/") || mime.starts_with("video/") {
        Some(Local::Media(
            serde_json::json!({"mime":mime,"base64":STANDARD.encode(&bytes)}),
            mime.starts_with("video/"),
            bytes.len(),
        ))
    } else {
        Some(Local::Text(String::from_utf8(bytes).ok()?))
    }
}
pub(crate) fn paste() -> Local {
    #[cfg(target_os = "linux")]
    let result = read_clipboard();
    #[cfg(windows)]
    let result = clipboard_win::get_clipboard_string().ok().map(Local::Text);
    #[cfg(target_os = "macos")]
    let result = transfer(&["/usr/bin/pbpaste"], None, 64 * 1024 * 1024)
        .ok()
        .and_then(|s| String::from_utf8(s).ok())
        .map(Local::Text);
    #[cfg(not(any(target_os = "linux", windows, target_os = "macos")))]
    let result = None;
    result.unwrap_or_else(|| Local::Notice("Clipboard unavailable. Use terminal paste.".into()))
}
