//! The files the web server keeps about accounts, which the Python server uses too.
//!
//! The Python server alone makes the tables. Whoever reads in order to change takes the write lock
//! first (`Db::change`), here as there, so neither changes a file behind the other's back.

pub mod access;
pub mod artifacts;
pub mod chats;
pub mod consent;
pub mod devices;
pub mod inside;
pub mod settings;
pub mod sites;
pub mod usage;

use std::{
    os::unix::fs::MetadataExt,
    path::PathBuf,
    sync::{Mutex, PoisonError},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use aws_lc_rs::{digest, rand};
use base64::{Engine as _, prelude::BASE64_URL_SAFE_NO_PAD};
use rusqlite::{Connection, OpenFlags, Transaction, TransactionBehavior};

/// A time or a number of rows from `contracts/limits.json`.
pub const fn limit(group: &str, name: &str) -> i64 {
    let limit = jarvis_contracts::LIMITS.at(group).at(name).whole();
    assert!(limit <= u32::MAX as usize, "too large in contracts/");
    limit.cast_signed() as i64
}

const IDLE_CONNECTIONS: usize = 4;

/// One SQLite file, with a few open connections to it.
pub struct Db {
    file: PathBuf,
    patience: Duration,
    /// Whether a link in its place is refused: it is a file of a profile.
    unlinked: bool,
    /// Each with the file it was opened on, which a restored copy may have replaced.
    idle: Mutex<Vec<((u64, u64), Connection)>>,
}

impl Db {
    /// `patience` is how long to wait for a lock another connection holds.
    pub fn new(file: PathBuf, patience: Duration) -> Self {
        Self {
            file,
            patience,
            unlinked: false,
            idle: Mutex::default(),
        }
    }

    /// The file of a profile, as `profilefiles.database` opens it: never another one by a link.
    pub fn of_profile(file: PathBuf, patience: Duration) -> Self {
        Self {
            unlinked: true,
            ..Self::new(file, patience)
        }
    }

    /// Reads one state of the file.
    pub fn read<T>(
        &self,
        work: impl FnOnce(&Transaction<'_>) -> rusqlite::Result<T>,
    ) -> anyhow::Result<T> {
        self.with(TransactionBehavior::Deferred, work)
    }

    /// Changes the file, alone from before the first read.
    pub fn change<T>(
        &self,
        work: impl FnOnce(&Transaction<'_>) -> rusqlite::Result<T>,
    ) -> anyhow::Result<T> {
        self.with(TransactionBehavior::Immediate, work)
    }

    /// The same for work that may be refused, or end in an error of another kind. Neither leaves
    /// anything of it in the file.
    pub fn change_unless<T, R>(
        &self,
        work: impl FnOnce(&Transaction<'_>) -> anyhow::Result<Result<T, R>>,
    ) -> anyhow::Result<Result<T, R>> {
        self.begin(TransactionBehavior::Immediate, work, Result::is_ok)
    }

    fn with<T>(
        &self,
        how: TransactionBehavior,
        work: impl FnOnce(&Transaction<'_>) -> rusqlite::Result<T>,
    ) -> anyhow::Result<T> {
        self.begin(how, |db| Ok(work(db)?), |_| true)
    }

    fn begin<T>(
        &self,
        how: TransactionBehavior,
        work: impl FnOnce(&Transaction<'_>) -> anyhow::Result<T>,
        is_kept: impl FnOnce(&T) -> bool,
    ) -> anyhow::Result<T> {
        let info = if self.unlinked {
            let info = std::fs::symlink_metadata(&self.file)?;
            anyhow::ensure!(info.is_file(), "a link, or no file");
            info
        } else {
            std::fs::metadata(&self.file)?
        };
        let now = (info.dev(), info.ino());
        let mut db = self.open(now)?;
        let transaction = db.transaction_with_behavior(how)?;
        let done = work(&transaction)?;
        if is_kept(&done) {
            transaction.commit()?;
        } else {
            transaction.rollback()?;
        }
        let mut idle = self.idle.lock().unwrap_or_else(PoisonError::into_inner);
        idle.retain(|(file, _)| *file == now);
        if idle.len() < IDLE_CONNECTIONS {
            idle.push((now, db));
        }
        Ok(done)
    }

    fn open(&self, now: (u64, u64)) -> anyhow::Result<Connection> {
        let kept = {
            let mut idle = self.idle.lock().unwrap_or_else(PoisonError::into_inner);
            idle.pop().filter(|(file, _)| *file == now)
        };
        if let Some((_, db)) = kept {
            return Ok(db);
        }
        // Never made here: a file that is not there is for the Python server to make.
        let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let db = if self.unlinked {
            // SQLite refuses a link anywhere on the way, so what is above the profile is resolved.
            let (Some(folder), Some(name)) = (self.file.parent(), self.file.file_name()) else {
                anyhow::bail!("no file");
            };
            let file = folder.canonicalize()?.join(name);
            Connection::open_with_flags(file, flags | OpenFlags::SQLITE_OPEN_NOFOLLOW)?
        } else {
            Connection::open_with_flags(&self.file, flags)?
        };
        db.busy_timeout(self.patience)?;
        db.pragma_update(None, "foreign_keys", true)?;
        Ok(db)
    }
}

fn since_1970() -> Duration {
    let since = SystemTime::now().duration_since(UNIX_EPOCH);
    since.unwrap_or_default()
}

/// The time in whole seconds.
pub fn now() -> i64 {
    since_1970().as_secs().cast_signed()
}

/// The time in nanoseconds.
pub fn nanos() -> i64 {
    i64::try_from(since_1970().as_nanos()).unwrap_or(i64::MAX)
}

/// The time in seconds, with what is past the last whole one.
pub fn clock() -> f64 {
    since_1970().as_secs_f64()
}

/// SHA-256 as hex: what is kept of a token, a code or an address.
pub fn hashed(words: &str) -> String {
    hex(&sha256(words.as_bytes()))
}

pub fn sha256(bytes: &[u8]) -> Vec<u8> {
    digest::digest(&digest::SHA256, bytes).as_ref().to_vec()
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// `N` bytes nobody can guess.
pub fn random<const N: usize>() -> anyhow::Result<[u8; N]> {
    let mut bytes = [0; N];
    rand::fill(&mut bytes)?;
    Ok(bytes)
}

/// A new secret in 43 letters, digits, dashes and underscores.
pub fn token() -> anyhow::Result<String> {
    Ok(base64url(&random::<32>()?))
}

pub fn base64url(bytes: &[u8]) -> String {
    BASE64_URL_SAFE_NO_PAD.encode(bytes)
}

#[cfg(test)]
pub mod tests {
    use super::*;

    /// A file of its own with these tables, deleted at the end.
    pub struct Kept(pub PathBuf);

    impl Kept {
        pub fn new(schema: &str) -> Self {
            let name = format!("jarvis-web-{}.sqlite3", token().unwrap());
            let file = std::env::temp_dir().join(name);
            let db = Connection::open(&file).unwrap();
            db.pragma_update(None, "journal_mode", "WAL").unwrap();
            db.execute_batch(schema).unwrap();
            Self(file)
        }

        pub fn db(&self) -> Db {
            Db::new(self.0.clone(), Duration::from_secs(5))
        }
    }

    impl Drop for Kept {
        fn drop(&mut self) {
            for end in ["", "-wal", "-shm"] {
                let mut name = self.0.clone().into_os_string();
                name.push(end);
                let _ = std::fs::remove_file(name);
            }
        }
    }

    #[test]
    fn hashes_and_secrets_are_written_as_python_writes_them() {
        assert_eq!(
            hashed("abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(base64url(b"\xfb\xff\xfea"), "-__-YQ");
        assert_eq!(token().unwrap().len(), 43);
        assert_ne!(token().unwrap(), token().unwrap());
    }

    #[test]
    fn a_change_that_fails_leaves_nothing_and_a_missing_file_is_not_made() {
        let kept = Kept::new("CREATE TABLE a (b INTEGER UNIQUE)");
        let db = kept.db();
        let twice = db.change(|db| {
            db.execute("INSERT INTO a VALUES (1)", [])?;
            db.execute("INSERT INTO a VALUES (1)", [])
        });
        assert!(twice.is_err());
        let count = |db: &Db| {
            db.read(|db| db.query_row("SELECT COUNT(*) FROM a", [], |row| row.get::<_, i64>(0)))
        };
        assert_eq!(count(&db).unwrap(), 0);
        let linked = Kept(std::env::temp_dir().join(format!("{}.sqlite3", token().unwrap())));
        std::os::unix::fs::symlink(&kept.0, &linked.0).unwrap();
        assert_eq!(count(&linked.db()).unwrap(), 0);
        let patience = Duration::from_secs(5);
        assert!(count(&Db::of_profile(linked.0.clone(), patience)).is_err());
        assert_eq!(count(&Db::of_profile(kept.0.clone(), patience)).unwrap(), 0);
        std::fs::remove_file(&kept.0).unwrap();
        assert!(count(&db).is_err());
        assert!(!kept.0.exists());
    }
}
