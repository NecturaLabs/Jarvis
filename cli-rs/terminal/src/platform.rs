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
        media(mime, &bytes)
    } else if mime == "text/uri-list" {
        file_item(std::str::from_utf8(&bytes).ok()?)
    } else {
        Some(Local::Text(String::from_utf8(bytes).ok()?))
    }
}

#[cfg(any(target_os = "linux", target_os = "macos", windows))]
fn file_item(text: &str) -> Option<Local> {
    let (source, video) = crate::draft::media_path(text)?;
    Some(Local::Media(source, video, 0))
}

#[cfg(any(target_os = "linux", target_os = "macos", windows))]
fn media(mime: &str, bytes: &[u8]) -> Option<Local> {
    use base64::{Engine, engine::general_purpose::STANDARD};
    let video = mime.starts_with("video/");
    let limit = if video { 64 } else { 20 };
    if bytes.is_empty() || bytes.len() > limit * 1024 * 1024 {
        return None;
    }
    Some(Local::Media(
        serde_json::json!({"mime":mime,"base64":STANDARD.encode(bytes)}),
        video,
        bytes.len(),
    ))
}

#[cfg(any(windows, test))]
fn bitmap_from_dib(dib: &[u8]) -> Option<Vec<u8>> {
    // CF_DIB has no BMP file header. Accept only the fixed-size BITMAPINFOHEADER
    // with direct pixels, no compression, masks or palette. Never decode here.
    let field = |offset| u32::from_le_bytes(dib[offset..offset + 4].try_into().unwrap());
    if dib.len() < 40
        || dib.len() > 20 * 1024 * 1024 - 14
        || field(0) != 40
        || dib[12..14] != [1, 0]
        || field(16) != 0
        || field(32) != 0
    {
        return None;
    }
    let depth = u16::from_le_bytes([dib[14], dib[15]]);
    let width = field(4) as i32;
    let height = (field(8) as i32).unsigned_abs();
    if !matches!(depth, 24 | 32) || width < 1 || height == 0 {
        return None;
    }
    let stride = (width as usize)
        .checked_mul(usize::from(depth))?
        .div_ceil(32)
        .checked_mul(4)?;
    let bytes = stride.checked_mul(height as usize)?;
    if bytes > dib.len() - 40 || field(20) != 0 && field(20) as usize != bytes {
        return None;
    }
    let mut bmp = Vec::with_capacity(54 + bytes);
    bmp.extend_from_slice(b"BM");
    bmp.extend_from_slice(&((54 + bytes) as u32).to_le_bytes());
    bmp.extend_from_slice(&[0; 4]);
    bmp.extend_from_slice(&54u32.to_le_bytes());
    bmp.extend_from_slice(&dib[..40 + bytes]);
    Some(bmp)
}

#[cfg(windows)]
fn read_clipboard() -> Option<Local> {
    use clipboard_win::{Clipboard, formats, get, is_format_avail, register_format, size};
    // Keep the clipboard locked from the size check through the copy. Reading
    // CF_BITMAP via a graphics API would allocate before we can apply a limit.
    let _clipboard = Clipboard::new_attempts(10).ok()?;
    if is_format_avail(formats::CF_HDROP) {
        if size(formats::CF_HDROP)?.get() > 128 * 1024 {
            return None;
        }
        let files: Vec<String> = get(formats::FileList).ok()?;
        return match files.as_slice() {
            [path] => file_item(path),
            _ => None,
        };
    }
    if let Some(png) = register_format("PNG").map(|n| n.get())
        && is_format_avail(png)
    {
        if size(png)?.get() > 20 * 1024 * 1024 {
            return None;
        }
        let bytes: Vec<u8> = get(formats::RawData(png)).ok()?;
        return media("image/png", &bytes);
    }
    if is_format_avail(formats::CF_DIB) {
        if size(formats::CF_DIB)?.get() > 20 * 1024 * 1024 {
            return None;
        }
        let dib: Vec<u8> = get(formats::RawData(formats::CF_DIB)).ok()?;
        return media("image/bmp", &bitmap_from_dib(&dib)?);
    }
    if size(formats::CF_UNICODETEXT)?.get() > 64 * 1024 * 1024 {
        return None;
    }
    get(formats::Unicode).ok().map(Local::Text)
}

#[cfg(any(target_os = "macos", test))]
fn mac_item(data: &[u8]) -> Option<Local> {
    let at = data.iter().position(|b| *b == b'\n')?;
    let body = &data[at + 1..];
    match &data[..at] {
        b"image/png" => media("image/png", body),
        b"image/jpeg" => media("image/jpeg", body),
        b"text/uri-list" => file_item(std::str::from_utf8(body).ok()?),
        _ => None,
    }
}

#[cfg(target_os = "macos")]
fn read_clipboard() -> Option<Local> {
    // Only fixed code is passed to the system interpreter. The pasteboard
    // object stays in AppKit, and the helper writes one typed item to stdout.
    const READ: &str = r#"
        ObjC.import('AppKit');
        function run() {
            const items = $.NSPasteboard.generalPasteboard.pasteboardItems;
            if (items.count !== 1) return;
            const item = items.objectAtIndex(0);
            const formats = [['public.file-url', 'text/uri-list'],
                             ['public.png', 'image/png'], ['public.jpeg', 'image/jpeg']];
            for (let i = 0; i < formats.length; i++) {
                if (!item.types.containsObject(formats[i][0])) continue;
                const bytes = item.dataForType(formats[i][0]);
                if (!bytes || !bytes.length) continue;
                if (bytes.length > 20 * 1024 * 1024) throw Error('Oversized item');
                const out = $.NSFileHandle.fileHandleWithStandardOutput;
                out.writeData($(formats[i][1] + '\n').dataUsingEncoding($.NSUTF8StringEncoding));
                out.writeData(bytes);
                return;
            }
        }
    "#;
    let command = ["/usr/bin/osascript", "-l", "JavaScript", "-e", READ];
    if let Ok(bytes) = transfer(&command, None, 20 * 1024 * 1024 + 32)
        && !bytes.is_empty()
    {
        return mac_item(&bytes);
    }
    let bytes = transfer(&["/usr/bin/pbpaste"], None, 64 * 1024 * 1024).ok()?;
    if bytes.is_empty() {
        return None;
    }
    Some(Local::Text(String::from_utf8(bytes).ok()?))
}

pub(crate) fn paste() -> Local {
    #[cfg(any(target_os = "linux", windows, target_os = "macos"))]
    let result = read_clipboard();
    #[cfg(not(any(target_os = "linux", windows, target_os = "macos")))]
    let result = None;
    result.unwrap_or_else(|| Local::Notice("Clipboard unavailable. Use terminal paste.".into()))
}

#[cfg(test)]
mod clipboard_tests {
    use super::*;

    #[test]
    fn windows_bitmap_wraps_only_bounded_uncompressed_pixels() {
        let mut dib = vec![0; 44];
        dib[0] = 40;
        dib[4] = 1;
        dib[8] = 1;
        dib[12] = 1;
        dib[14] = 24;
        dib[40..].copy_from_slice(&[1, 2, 3, 0]);
        let bmp = bitmap_from_dib(&dib).unwrap();
        assert_eq!(&bmp[..2], b"BM");
        assert_eq!(&bmp[2..6], &58u32.to_le_bytes());
        assert_eq!(&bmp[10..14], &54u32.to_le_bytes());
        assert_eq!(&bmp[14..], dib);
        assert!(bitmap_from_dib(&dib[..43]).is_none());
        for (i, value) in [
            (0, 12),
            (4, 10),
            (8, 99),
            (12, 2),
            (14, 8),
            (16, 1),
            (32, 1),
        ] {
            let mut invalid = dib.clone();
            invalid[i] = value;
            assert!(bitmap_from_dib(&invalid).is_none());
        }
    }

    #[test]
    fn native_binary_and_file_payloads_keep_bytes_out_of_draft_text() {
        let Local::Media(value, video, size) = mac_item(b"image/png\n\x89PNG\r\n\x1a\n").unwrap()
        else {
            panic!()
        };
        assert_eq!(
            value,
            serde_json::json!({"mime":"image/png","base64":"iVBORw0KGgo="})
        );
        assert!(!video && size == 8);
        assert!(mac_item(b"text/uri-list\nfile://host/one.png").is_none());
        assert!(mac_item(b"image/png\n").is_none());
        assert!(mac_item(b"image/png").is_none());
        assert!(mac_item(b"text/plain\ncommand").is_none());
        #[cfg(unix)]
        assert!(matches!(
            mac_item(b"text/uri-list\nfile:///demo/clip.mov"),
            Some(Local::Media(_, true, 0))
        ));
    }
}
