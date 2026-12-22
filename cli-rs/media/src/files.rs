//! Read only regular files through checked ancestors. Keep public copies separate from the project.
use crate::{Result, check};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::{self, Read};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::AtomicBool;
use tempfile::TempDir;

pub const MIB: usize = 1024 * 1024;
pub const MAX_IMAGE: usize = 20 * MIB;
const INVALID: &str = "Select regular files without hidden files, links or agent configuration.";
const MIXED: &str = "This folder also holds hidden files, links or agent configuration. Choose the folder with only the built page, such as dist.";
const OUTSIDE: &str = "Choose a folder in the project, by its path from the project folder.";
const LIMIT: &str = "Build exceeds limits or changed while copying.";
const INDEX: &str = "Choose a build directory containing index.html. Use . for the project root.";
const PRIVATE: &str = "Choose a folder containing only public static assets.";
const ASSETS: &[&str] = &[
    "html",
    "css",
    "js",
    "mjs",
    "svg",
    "png",
    "jpg",
    "jpeg",
    "webp",
    "avif",
    "gif",
    "ico",
    "woff",
    "woff2",
    "ttf",
    "otf",
    "pdf",
    "webmanifest",
];

pub fn safe_name(name: &str) -> bool {
    let value = name.trim_end_matches([' ', '.']).to_lowercase();
    !value.is_empty()
        && !name.starts_with('.')
        && !name.contains(['\\', ':', '/'])
        && !name.chars().any(char::is_control)
        && !value.ends_with(".instructions.md")
        && !matches!(
            value.as_str(),
            "agents.md"
                | "agents.override.md"
                | "claude.md"
                | "claude.local.md"
                | "gemini.md"
                | "copilot-instructions.md"
        )
}

pub fn protected() -> Vec<PathBuf> {
    let home = std::env::home_dir().unwrap_or_default();
    let mut dirs = vec![home.join(".config"), home.join(".local").join("state")];
    #[cfg(target_os = "macos")]
    dirs.push(home.join("Library").join("Application Support"));
    #[cfg(windows)]
    {
        dirs.push(home.join("AppData").join("Roaming"));
        dirs.push(home.join("AppData").join("Local"));
    }
    for var in [
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "APPDATA",
        "LOCALAPPDATA",
    ] {
        if let Some(dir) = std::env::var_os(var)
            .map(PathBuf::from)
            .filter(|v| v.is_absolute())
        {
            dirs.push(dir);
        }
    }
    dirs.into_iter()
        .flat_map(|dir| ["jarvis", "jarvis-host"].map(|name| dir.join(name)))
        .map(|dir| dir.canonicalize().unwrap_or(dir))
        .collect()
}

fn invalid() -> io::Error {
    io::ErrorKind::InvalidData.into()
}

#[cfg(unix)]
fn open(path: &Path, directory: bool) -> io::Result<File> {
    use rustix::fs::{self as at, AtFlags, FileType, Mode, OFlags};
    if !path.is_absolute() {
        return Err(invalid());
    }
    let mut file = File::open("/")?;
    let mut parts = path.components().skip(1).peekable();
    while let Some(part) = parts.next() {
        let Component::Normal(name) = part else {
            return Err(invalid());
        };
        let mut flags = OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::RDONLY | OFlags::NONBLOCK;
        if directory || parts.peek().is_some() {
            flags |= OFlags::DIRECTORY;
        } else {
            let stat = at::statat(&file, name, AtFlags::SYMLINK_NOFOLLOW)?;
            if FileType::from_raw_mode(stat.st_mode) != FileType::RegularFile || stat.st_nlink != 1
            {
                return Err(invalid());
            }
        }
        file = at::openat(&file, name, flags, Mode::empty())?.into();
    }
    Ok(file)
}

#[cfg(windows)]
fn open(path: &Path, directory: bool) -> io::Result<File> {
    use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
    use std::path::Prefix;
    use windows_sys::Win32::Storage::FileSystem::*;
    let mut parts = path.components().peekable();
    let Some(Component::Prefix(drive)) = parts.next() else {
        return Err(invalid());
    };
    if !matches!(drive.kind(), Prefix::Disk(_) | Prefix::VerbatimDisk(_)) || !path.is_absolute() {
        return Err(invalid());
    }
    let mut current = PathBuf::from(drive.as_os_str());
    let mut parents = Vec::new();
    while let Some(part) = parts.next() {
        match part {
            Component::RootDir => {}
            Component::Normal(name) => {
                let value = name.to_str().ok_or_else(invalid)?;
                let base = value
                    .split('.')
                    .next()
                    .unwrap_or_default()
                    .trim_end()
                    .to_uppercase();
                if value.contains(':')
                    || value.ends_with([' ', '.'])
                    || matches!(
                        base.as_str(),
                        "CON" | "NUL" | "PRN" | "AUX" | "CONIN$" | "CONOUT$"
                    )
                    || (base.starts_with("COM") || base.starts_with("LPT"))
                        && base.chars().count() == 4
                {
                    return Err(invalid());
                }
            }
            _ => return Err(invalid()),
        }
        current.push(part.as_os_str());
        let file = File::options()
            .read(true)
            .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS)
            .open(&current)?;
        let meta = file.metadata()?;
        if meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT != 0
            || meta.is_dir() != (directory || parts.peek().is_some())
        {
            return Err(invalid());
        }
        parents.push(file);
    }
    parents.pop().ok_or_else(invalid)
}

#[cfg(unix)]
fn revision(file: &File) -> io::Result<(u64, String)> {
    use std::os::unix::fs::MetadataExt;
    let meta = file.metadata()?;
    if !meta.is_file() || meta.nlink() != 1 {
        return Err(invalid());
    }
    Ok((
        meta.len(),
        format!(
            "{}:{}:{}:{}:{}:{}",
            meta.dev(),
            meta.ino(),
            meta.mtime(),
            meta.mtime_nsec(),
            meta.ctime(),
            meta.ctime_nsec()
        ),
    ))
}

#[cfg(windows)]
fn revision(file: &File) -> io::Result<(u64, String)> {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Storage::FileSystem::*;
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: file owns the handle and info is writable for the duration of this call.
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } == 0 {
        return Err(io::Error::last_os_error());
    }
    let meta = file.metadata()?;
    if !meta.is_file() || info.nNumberOfLinks != 1 {
        return Err(invalid());
    }
    Ok((
        meta.len(),
        format!(
            "{}:{}:{}:{:?}",
            info.dwVolumeSerialNumber,
            info.nFileIndexHigh,
            info.nFileIndexLow,
            meta.modified()?
        ),
    ))
}

pub fn read(path: &Path, limit: usize) -> io::Result<Vec<u8>> {
    let file = open(path, false)?;
    let before = revision(&file)?;
    if before.0 > limit as u64 {
        return Err(invalid());
    }
    let mut data = Vec::new();
    (&file).take(limit as u64 + 1).read_to_end(&mut data)?;
    if data.len() as u64 != before.0
        || revision(&file)? != before
        || revision(&open(path, false)?)? != before
    {
        return Err(invalid());
    }
    Ok(data)
}

pub type Assets = BTreeMap<String, Vec<u8>>;

#[cfg(unix)]
fn entries<'a>(
    dir: &'a File,
    _: &Path,
) -> io::Result<impl Iterator<Item = io::Result<(String, bool)>> + 'a> {
    use rustix::fs::{self as at, AtFlags, FileType};
    Ok(at::Dir::read_from(dir)?.filter_map(move |item| {
        let item = match item {
            Ok(item) => item,
            Err(e) => return Some(Err(e.into())),
        };
        let name = item.file_name();
        if matches!(name.to_bytes(), b"." | b"..") {
            return None;
        }
        Some((|| {
            let stat = at::statat(dir, name, AtFlags::SYMLINK_NOFOLLOW)?;
            let folder = match FileType::from_raw_mode(stat.st_mode) {
                FileType::Directory => true,
                FileType::RegularFile if stat.st_nlink == 1 => false,
                _ => return Err(invalid()),
            };
            Ok((name.to_str().map_err(|_| invalid())?.to_owned(), folder))
        })())
    }))
}

#[cfg(windows)]
fn entries(
    _: &File,
    folder: &Path,
) -> io::Result<impl Iterator<Item = io::Result<(String, bool)>>> {
    Ok(fs::read_dir(folder)?.map(|item| {
        let item = item?;
        let kind = item.file_type()?;
        if !kind.is_file() && !kind.is_dir() {
            return Err(invalid());
        }
        Ok((
            item.file_name().into_string().map_err(|_| invalid())?,
            kind.is_dir(),
        ))
    }))
}

pub fn assets(root: &Path, public: bool, cancel: &AtomicBool) -> Result<Assets> {
    let mut files = Assets::new();
    let mut remaining = 48 * MIB;
    let mut folders = vec![root.to_owned()];
    let private = protected();
    let mut count = 0;
    while let Some(folder) = folders.pop() {
        check(cancel)?;
        let guard = open(&folder, true).map_err(|_| INVALID)?;
        let actual = folder.canonicalize().map_err(|_| INVALID)?;
        if private.iter().any(|dir| actual.starts_with(dir)) {
            return Err(INVALID);
        }
        for item in entries(&guard, &folder).map_err(|_| INDEX)? {
            check(cancel)?;
            count += 1;
            if count > 4096 {
                return Err(LIMIT);
            }
            let (name, directory) = item.map_err(|_| MIXED)?;
            if !public && (!safe_name(&name) || directory && name == "node_modules") {
                continue; // The preview never copies these, so a project folder can be opened as it is.
            }
            if !safe_name(&name) {
                return Err(MIXED);
            }
            let path = folder.join(name);
            if directory {
                folders.push(path);
                continue;
            }
            if files.len() >= 1024 {
                return Err(LIMIT);
            }
            if public && !asset(&path) {
                return Err(PRIVATE);
            }
            let key = path
                .strip_prefix(root)
                .map_err(|_| INVALID)?
                .to_str()
                .ok_or(INVALID)?
                .replace('\\', "/");
            let data = read(&path, remaining.min(MAX_IMAGE)).map_err(|_| LIMIT)?;
            remaining -= data.len();
            files.insert(key, data);
        }
    }
    if !files.contains_key("index.html") {
        return Err(INDEX);
    }
    Ok(files)
}

fn asset(path: &Path) -> bool {
    path.extension()
        .and_then(|s| s.to_str())
        .is_some_and(|ext| ASSETS.iter().any(|suffix| suffix.eq_ignore_ascii_case(ext)))
}

/// Name the file that made `assets` refuse a folder, so it can be moved or removed.
pub fn in_the_way(root: &Path, path: &str, public: bool, refusal: &str) -> Option<String> {
    if refusal != PRIVATE && refusal != MIXED {
        return None;
    }
    let path = Path::new(path.trim());
    let start = root.join(path.strip_prefix(root).unwrap_or(path));
    let start = if start.ends_with("index.html") {
        start.parent()?.to_owned()
    } else {
        start
    };
    let mut folders = vec![start];
    let mut left = 4096;
    while let Some(folder) = folders.pop() {
        for item in fs::read_dir(folder).ok()?.flatten() {
            left -= 1;
            let (path, kind) = (item.path(), item.file_type().ok()?);
            let plain = item.file_name().to_str().is_some_and(safe_name);
            if !public && (!plain || kind.is_dir() && item.file_name() == "node_modules") {
                continue;
            }
            if left == 0 || !plain || kind.is_symlink() || public && !kind.is_dir() && !asset(&path)
            {
                let shown = path.strip_prefix(root).ok()?;
                return Some(shown.to_str()?.replace('\\', "/"));
            }
            if kind.is_dir() {
                folders.push(path);
            }
        }
    }
    None
}

pub fn digest(data: &[u8]) -> String {
    jarvis_contracts::words::hex(&Sha256::digest(data))
}

/// Match the sorted, ASCII-escaped JSON manifest used by the original CLI.
pub fn manifest(files: &Assets) -> String {
    let rows = files
        .iter()
        .map(|(name, data)| {
            let mut key = String::new();
            for c in serde_json::Value::String(name.clone()).to_string().chars() {
                if c.is_ascii() {
                    key.push(c);
                } else {
                    for unit in c.encode_utf16(&mut [0; 2]) {
                        key.push_str(&format!("\\u{unit:04x}"));
                    }
                }
            }
            format!("{key}: \"{}\"", digest(data))
        })
        .collect::<Vec<_>>();
    digest(format!("{{{}}}", rows.join(", ")).as_bytes())
}

pub struct Snapshot {
    pub dir: TempDir,
    pub output: PathBuf,
    pub digest: String,
}

impl Snapshot {
    pub fn new(root: &Path, path: &str, public: bool, cancel: &AtomicBool) -> Result<Self> {
        let path = Path::new(path.trim());
        // A full path to something in the project is the same choice as a relative one.
        let path = match path.strip_prefix(root) {
            Ok(inside) => inside,
            Err(_) if path.is_absolute() => return Err(OUTSIDE),
            Err(_) if path.as_os_str().is_empty() => return Err(INDEX),
            Err(_) => path,
        };
        if path.as_os_str().len() > 200 || !root.is_absolute() {
            return Err(INDEX);
        }
        let mut output = PathBuf::new();
        for component in path.components() {
            match component {
                Component::CurDir => {}
                Component::Normal(name) if name.to_str().is_some_and(safe_name) => {
                    output.push(name)
                }
                _ => return Err(INVALID),
            }
        }
        if output.file_name().is_some_and(|name| name == "index.html") {
            output.pop();
        }
        let files = assets(&root.join(&output), public, cancel)?;
        let digest = manifest(&files);
        let mut builder = tempfile::Builder::new();
        builder.prefix("jarvis-preview-");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            builder.permissions(fs::Permissions::from_mode(0o700));
        }
        let dir = builder.tempdir().map_err(|_| LIMIT)?;
        let build = dir.path().join("build");
        for (path, data) in files {
            check(cancel)?;
            let dest = build.join(path);
            fs::create_dir_all(dest.parent().ok_or(INVALID)?).map_err(|_| LIMIT)?;
            fs::write(&dest, data).map_err(|_| LIMIT)?;
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(dest, fs::Permissions::from_mode(0o400)).map_err(|_| LIMIT)?;
            }
        }
        Ok(Self {
            dir,
            output,
            digest,
        })
    }
}
