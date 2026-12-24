//! The digests of the model files. Reading gigabytes takes long, so the digest of a file that was
//! read whole is kept with what changes when the file is written, and it is read again only then.

use std::{
    fs::{File, Metadata, OpenOptions},
    io::{self, Read as _},
    os::unix::fs::{MetadataExt as _, OpenOptionsExt as _},
    path::Path,
    sync::{
        Arc,
        atomic::{AtomicU64, Ordering},
    },
    time::Instant,
};

use jarvis_services::{Place, files};
use rustix::fs::{OFlags, fstatfs};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sha2::{Digest as _, Sha256};

/// In Jarvis's state folder.
const FILE: &str = "model-digests.json";
const VERSION: u64 = 1;
const PIECE: usize = 1 << 20;
/// Btrfs, ext4, XFS and tmpfs. On them Linux sets the time of a change itself, and gives two changes
/// two times. FAT, NTFS and a network drive may show a changed file as it was before.
const TELLS_CHANGES: [i64; 4] = [0x9123_683e, 0xef53, 0x5846_5342, 0x0102_1994];

/// How far the reading is, for who waits for it.
#[derive(Clone)]
pub struct Progress {
    began: Instant,
    /// The milliseconds after which the last piece came.
    last: Arc<AtomicU64>,
}

impl Progress {
    pub fn new() -> Self {
        let began = Instant::now();
        let last = Arc::default();
        Self { began, last }
    }

    pub fn note(&self) {
        self.last.store(self.now(), Ordering::Relaxed);
    }

    fn now(&self) -> u64 {
        u64::try_from(self.began.elapsed().as_millis()).unwrap_or(u64::MAX)
    }

    /// For how many milliseconds nothing came.
    pub fn silent(&self) -> u64 {
        self.now().saturating_sub(self.last.load(Ordering::Relaxed))
    }
}

/// What the file was when it was read. The kernel sets `changed` itself, also when somebody puts
/// the size and the time of writing back.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
struct Seen {
    size: u64,
    inode: u64,
    written: (i64, i64),
    changed: (i64, i64),
}

impl Seen {
    fn of(found: &Metadata) -> Self {
        Self {
            size: found.size(),
            inode: found.ino(),
            written: (found.mtime(), found.mtime_nsec()),
            changed: (found.ctime(), found.ctime_nsec()),
        }
    }
}

#[derive(Clone, Deserialize, Serialize)]
struct Kept {
    #[serde(flatten)]
    seen: Seen,
    sha256: String,
}

fn tells_changes(file: &File) -> bool {
    fstatfs(file).is_ok_and(|on| TELLS_CHANGES.contains(&on.f_type))
}

pub struct Digests {
    path: Option<String>,
    before: Map<String, Value>,
    now: Map<String, Value>,
    progress: Progress,
}

impl Digests {
    /// With none kept from before, and no file to keep them in.
    #[cfg(test)]
    pub fn none() -> Self {
        Self {
            path: None,
            before: Map::new(),
            now: Map::new(),
            progress: Progress::new(),
        }
    }

    /// The ones that were kept. A record that is damaged, or that others can read, keeps none.
    pub fn of(place: &Place, progress: Progress) -> Self {
        let path = format!("{}/{FILE}", place.state);
        let text = files::read_private(&path).ok().flatten();
        let read = text.and_then(|text| serde_json::from_str::<Value>(&text).ok());
        let read = read.filter(|read| read["version"] == VERSION);
        let before = read.and_then(|read| read["files"].as_object().cloned());
        Self {
            // The doctor makes no folder for it.
            path: Path::new(&place.state).is_dir().then_some(path),
            before: before.unwrap_or_default(),
            now: Map::new(),
            progress,
        }
    }

    /// The SHA-256 of a file. One that is a link is followed only when it is `linked`.
    pub fn sha256(&mut self, path: &Path, linked: bool) -> io::Result<String> {
        self.progress.note();
        let mut open = OpenOptions::new();
        if !linked {
            let flags = OFlags::NOFOLLOW.bits().cast_signed();
            open.custom_flags(flags);
        }
        let mut file = open.read(true).open(path)?;
        let seen = Seen::of(&file.metadata()?);
        let name = path.to_str().filter(|_| tells_changes(&file));
        if let Some(kept) = name.and_then(|name| self.kept(name, &seen)) {
            return Ok(kept);
        }
        let sha256 = self.read(&mut file)?;
        let is_same = Seen::of(&file.metadata()?) == seen; // nobody wrote it meanwhile
        if let Some(name) = name.filter(|_| is_same) {
            let sha256 = sha256.clone();
            let kept = serde_json::to_value(Kept { seen, sha256 })?;
            self.now.insert(name.to_owned(), kept);
        }
        Ok(sha256)
    }

    fn kept(&mut self, name: &str, seen: &Seen) -> Option<String> {
        let value = self.now.get(name).or_else(|| self.before.get(name))?;
        let kept = Kept::deserialize(value).ok()?;
        let whole =
            kept.sha256.len() == 64 && kept.sha256.bytes().all(|one| one.is_ascii_hexdigit());
        if kept.seen != *seen || !whole {
            return None;
        }
        let value = value.clone();
        self.now.insert(name.to_owned(), value);
        Some(kept.sha256)
    }

    fn read(&self, file: &mut File) -> io::Result<String> {
        let mut digest = Sha256::new();
        let mut piece = vec![0; PIECE];
        loop {
            let read = match file.read(&mut piece) {
                Err(why) if why.kind() == io::ErrorKind::Interrupted => continue,
                read => read?,
            };
            if read == 0 {
                let digest = digest.finalize();
                return Ok(digest.iter().map(|byte| format!("{byte:02x}")).collect());
            }
            digest.update(&piece[..read]);
            self.progress.note();
        }
    }

    /// Keeps the digests of the files that were asked for, and of `others` as they were. When that
    /// fails, those files are read whole again.
    pub fn save(self, whole: bool) {
        let mut files = self.now;
        if !whole {
            for (name, kept) in &self.before {
                files.entry(name.clone()).or_insert_with(|| kept.clone());
            }
        }
        if let Some(path) = self.path.filter(|_| files != self.before) {
            let record = json!({"version": VERSION, "files": files});
            let _ = files::write_private(&path, &format!("{record}\n"));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_digest_is_kept_only_where_a_change_cannot_be_hidden() {
        let mut digests = Digests::none();
        // A file that stays as it is, on a file system that is not known to tell of a change.
        let elsewhere = Path::new("/proc/version");
        assert_eq!(digests.sha256(elsewhere, true).unwrap().len(), 64);
        assert!(digests.now.is_empty());
    }
}
