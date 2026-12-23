//! The files of an account's workspace, as `webchat/workspaces.py` reads and changes them.
//!
//! Commands of the account's agent write here too, so each folder is opened by itself, without
//! following a link, and what is done in it is done by the open folder. The Python server mounts
//! the workspace and says who may change it now.

pub mod change;
pub mod download;
#[cfg_attr(
    not(test),
    expect(dead_code, reason = "for the engine, which nothing calls yet")
)]
pub mod fetch;

use std::{
    io,
    sync::atomic::{AtomicU8, Ordering},
};

use jarvis_contracts::LIMITS;
use rustix::{
    fs::{FileType, OFlags, Stat},
    io::Errno,
};
use serde_json::{Map, Value, json};

use crate::{
    store::{hashed, inside::Inside},
    words::is_format,
};

/// What one file that comes from outside may have.
pub const LARGEST_FILE: usize = 50 * 1024 * 1024;
pub const LARGEST_PREVIEW: usize = 128 * 1024;
const MOST_LISTED: usize = 200;
/// The entries that one count of folders looks at.
const MOST_COUNTED: usize = 100_000;
const LONGEST_PATH: usize = LIMITS.at("file_path").at("characters").whole();
const DEEPEST: usize = LIMITS.at("file_path").at("depth").whole();
const LONGEST_NAME: usize = 255;
/// At the top of a workspace, never files of it: the disk's own and the commands' scratch folder.
const OF_THE_SYSTEM: [&str; 2] = ["lost+found", ".tmp"];
/// Letters that make, or look as if they make, a path.
const PATH_MARKS: [char; 5] = ['/', '\\', '\u{2044}', '\u{2215}', '\u{29f8}'];

/// Why something was not done, by the kinds the Python server tells apart.
#[derive(Debug, PartialEq)]
pub enum Wrong {
    /// The path, name, revision or text cannot be.
    Value,
    /// It is missing, a link, or no file.
    Io,
    Exists,
    /// Other changes held its folder all the time.
    Busy,
    /// The file is no longer the one that was read.
    Stale,
    TooLarge,
    /// The Python server says what happens: a name here is no Unicode.
    Unsure,
}

impl From<io::Error> for Wrong {
    fn from(error: io::Error) -> Self {
        match error.kind() {
            io::ErrorKind::AlreadyExists => Self::Exists,
            io::ErrorKind::TimedOut => Self::Busy,
            _ => Self::Io,
        }
    }
}

impl From<Errno> for Wrong {
    fn from(error: Errno) -> Self {
        io::Error::from(error).into()
    }
}

pub type Done<T> = Result<T, Wrong>;

/// The parts of a path in the workspace, none for the workspace itself.
pub fn parts(path: &str) -> Done<Vec<&str>> {
    if matches!(path, "" | ".") {
        return Ok(Vec::new());
    }
    if path.chars().count() > LONGEST_PATH || path.starts_with('/') || path.contains(['\\', '\0']) {
        return Err(Wrong::Value);
    }
    if path.split('/').any(|part| matches!(part, "." | "..")) {
        return Err(Wrong::Value);
    }
    let parts: Vec<&str> = path.split('/').filter(|part| !part.is_empty()).collect();
    if parts.len() > DEEPEST || OF_THE_SYSTEM.contains(&parts[0]) {
        return Err(Wrong::Value);
    }
    Ok(parts)
}

/// Whether part of a name cannot be seen, or ends a line.
fn is_hidden(letter: char) -> bool {
    letter.is_control() || is_format(letter) || matches!(letter, '\u{2028}' | '\u{2029}')
}

/// Opens the folder at `parts`, a step at a time: a link on the way is an error.
pub fn open(root: &Inside, parts: &[impl AsRef<str>]) -> Done<Inside> {
    let mut folder = root.step(".")?;
    for part in parts {
        folder = folder.step(part.as_ref())?;
    }
    Ok(folder)
}

/// What tells whether a file is still the one that was read.
pub fn revision(info: &Stat) -> String {
    let nanos = |seconds, part| i128::from(seconds) * 1_000_000_000 + i128::from(part);
    let changed = nanos(info.st_mtime, info.st_mtime_nsec);
    let touched = nanos(info.st_ctime, info.st_ctime_nsec);
    let (device, inode, size) = (info.st_dev, info.st_ino, info.st_size);
    hashed(&format!("{device}:{inode}:{size}:{changed}:{touched}"))
}

/// When a file was changed, in the whole seconds that Python makes of its fraction.
#[expect(clippy::cast_precision_loss, clippy::cast_possible_truncation)]
fn seconds(info: &Stat) -> i64 {
    (info.st_mtime as f64 + 1e-9 * info.st_mtime_nsec as f64) as i64
}

fn kind(info: &Stat) -> FileType {
    FileType::from_raw_mode(info.st_mode)
}

struct Entry {
    name: String,
    is_folder: bool,
    row: Value,
}

fn entries(root: &Inside, parts: &[&str]) -> Done<(Vec<Entry>, bool)> {
    let folder = open(root, parts)?;
    let prefix = parts.join("/");
    let mut found: Vec<Entry> = Vec::new();
    for name in folder.names()? {
        let name = name?;
        if parts.is_empty() && OF_THE_SYSTEM.iter().any(|own| name == own.as_bytes()) {
            continue;
        }
        let Ok(info) = folder.info(&name) else {
            continue;
        };
        let is_folder = match kind(&info) {
            FileType::Directory => true,
            FileType::RegularFile => false,
            _ => continue,
        };
        if found.len() >= MOST_LISTED {
            return Ok((sorted(found), true));
        }
        let name = String::from_utf8(name).map_err(|_| Wrong::Unsure)?;
        let path = match prefix.as_str() {
            "" => name.clone(),
            prefix => format!("{prefix}/{name}"),
        };
        let mut row = json!({
            "name": name,
            "path": path,
            "kind": if is_folder { "dir" } else { "file" },
            "size": info.st_size,
            "mtime": seconds(&info),
        });
        if !is_folder {
            row["revision"] = revision(&info).into();
        }
        found.push(Entry {
            name,
            is_folder,
            row,
        });
    }
    Ok((sorted(found), false))
}

fn sorted(mut found: Vec<Entry>) -> Vec<Entry> {
    found.sort_by_cached_key(|entry| (!entry.is_folder, entry.name.to_lowercase()));
    found
}

/// The files and folders in one folder.
pub fn list(root: &Inside, path: &str) -> Done<Map<String, Value>> {
    let parts = parts(path)?;
    let (found, truncated) = entries(root, &parts)?;
    let rows: Vec<Value> = found.into_iter().map(|entry| entry.row).collect();
    Ok(map(json!({
        "path": parts.join("/"),
        "entries": rows,
        "truncated": truncated,
    })))
}

/// How many counts of folders are under way: each may read many of them.
static COUNTS: AtomicU8 = AtomicU8::new(0);
const MOST_COUNTS: u8 = 2;

struct Count;

impl Count {
    fn begin() -> Option<Self> {
        let more = |now: u8| (now < MOST_COUNTS).then_some(now + 1);
        let begun = COUNTS.try_update(Ordering::AcqRel, Ordering::Acquire, more);
        begun.is_ok().then_some(Self)
    }
}

impl Drop for Count {
    fn drop(&mut self) {
        COUNTS.fetch_sub(1, Ordering::AcqRel);
    }
}

/// What is in each folder of a folder. One that cannot be counted whole is left out.
pub fn totals(root: &Inside, path: &str) -> Done<Map<String, Value>> {
    let mut totals = Map::new();
    let Some(_count) = Count::begin() else {
        return Ok(totals);
    };
    let parts = parts(path)?;
    let (found, _) = entries(root, &parts)?;
    let folder = open(root, &parts)?;
    let mut left = Some(MOST_COUNTED);
    for entry in found.iter().filter(|entry| entry.is_folder) {
        if left.is_none() {
            break;
        }
        if let Some((files, bytes)) = count(&folder, entry.name.as_bytes(), 1, &mut left) {
            let path = entry.row["path"].as_str().unwrap_or_default();
            totals.insert(path.to_owned(), json!({"files": files, "bytes": bytes}));
        }
    }
    Ok(totals)
}

/// `left` is how many entries may still be looked at, `None` once there were more.
fn count(
    above: &Inside,
    name: &[u8],
    depth: usize,
    left: &mut Option<usize>,
) -> Option<(u64, i64)> {
    if depth > DEEPEST {
        return None;
    }
    let folder = above.step(name).ok()?;
    let (mut files, mut bytes) = (0, 0);
    for name in folder.names().ok()? {
        *left = left.and_then(|left| left.checked_sub(1));
        (*left)?;
        let name = name.ok()?;
        let info = folder.info(&name).ok()?;
        match kind(&info) {
            FileType::RegularFile => {
                files += 1;
                bytes += info.st_size;
            }
            FileType::Directory => {
                let below = count(&folder, &name, depth + 1, left)?;
                files += below.0;
                bytes += below.1;
            }
            _ => {}
        }
    }
    Some((files, bytes))
}

/// The start of a file, as text where it is text.
pub fn preview(root: &Inside, path: &str, limit: usize) -> Done<Map<String, Value>> {
    let parts = parts(path)?;
    let (name, above) = parts.split_last().ok_or(Wrong::Value)?;
    let file = open(root, above)?.file(name, OFlags::RDONLY)?;
    let info = rustix::fs::fstat(&file)?;
    if kind(&info) != FileType::RegularFile {
        return Err(Wrong::Io);
    }
    let mut read = Vec::new();
    let most = limit as u64 + 1;
    io::Read::read_to_end(&mut io::Read::take(&file, most), &mut read)?;
    if info.st_nlink != 1 || revision(&rustix::fs::fstat(&file)?) != revision(&info) {
        return Err(Wrong::Io);
    }
    let truncated = read.len() > limit;
    read.truncate(limit);
    let content = text(&read, truncated);
    let binary = content.is_none();
    Ok(map(json!({
        "revision": revision(&info),
        "path": parts.join("/"),
        "name": name,
        "size": info.st_size,
        "binary": binary,
        "truncated": truncated && !binary,
        "content": content.unwrap_or_default(),
    })))
}

/// The text in `bytes`: UTF-8, or UTF-16 that says so. `None` when it is something else.
fn text(bytes: &[u8], truncated: bool) -> Option<String> {
    const PROBED: usize = 8192;
    let wide = |bytes: &[u8], read: fn([u8; 2]) -> u16| {
        let (pairs, rest) = bytes.as_chunks::<2>();
        let mut units: Vec<u16> = pairs.iter().map(|pair| read(*pair)).collect();
        if truncated {
            // The last letter may be cut in half.
            units.pop_if(|unit| (0xd800..0xdc00).contains(unit));
        } else if !rest.is_empty() {
            return None;
        }
        String::from_utf16(&units)
            .ok()
            .filter(|text| !text.contains('\0'))
    };
    match bytes {
        [0xff, 0xfe, 0, 0, ..] | [0, 0, 0xfe, 0xff, ..] => None,
        [0xff, 0xfe, rest @ ..] => wide(rest, u16::from_le_bytes),
        [0xfe, 0xff, rest @ ..] => wide(rest, u16::from_be_bytes),
        _ if bytes[..bytes.len().min(PROBED)].contains(&0) => None,
        _ => {
            let bytes = bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes);
            Some(String::from_utf8_lossy(bytes).into_owned())
        }
    }
}

fn map(value: Value) -> Map<String, Value> {
    match value {
        Value::Object(map) => map,
        _ => Map::new(),
    }
}
