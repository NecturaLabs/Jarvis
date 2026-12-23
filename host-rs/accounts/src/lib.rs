//! The accounts of Jarvis Web: who may enter, their sign-ins and sessions, and what they used.
//!
//! The web server and `jarvisctl webchat` work on the same files with this. The Python server and
//! `jarvisctl` make the tables, from `contracts/accounts.json`. Whoever reads in order to change
//! takes the write lock first (`Db::change`), here as there, so neither changes a file behind the
//! other's back.

pub mod access;
pub mod site;
#[cfg(any(test, feature = "trials"))]
pub mod trials;
pub mod usage;
pub mod words;

use std::{
    fs::{DirBuilder, OpenOptions, Permissions},
    io::ErrorKind,
    os::unix::fs::{
        DirBuilderExt as _, MetadataExt as _, OpenOptionsExt as _, PermissionsExt as _,
    },
    path::{Path, PathBuf},
    sync::{LazyLock, Mutex, PoisonError},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use rusqlite::{Connection, OpenFlags, Transaction, TransactionBehavior};
use serde::Deserialize;

/// A time or a number of rows from `contracts/limits.json`.
pub const fn limit(group: &str, name: &str) -> i64 {
    let limit = jarvis_contracts::LIMITS.at(group).at(name).whole();
    assert!(limit <= u32::MAX as usize, "too large in contracts/");
    limit.cast_signed() as i64
}

const IDLE_CONNECTIONS: usize = 4;
/// How long to wait before a lock is tried again that `SQLite` does not wait for.
const AGAIN: Duration = Duration::from_millis(10);

/// The tables of one file, and the columns that one of an earlier release may lack.
#[derive(Deserialize)]
pub(crate) struct Tables {
    /// Statements that change nothing where all is as it should be.
    tables: Vec<String>,
    /// The table, the column and what it is.
    columns: Vec<[String; 3]>,
}

/// `contracts/accounts.json`.
#[derive(Deserialize)]
pub(crate) struct Made {
    pub access: Tables,
    pub usage: Tables,
    consent: Tables,
    devices: Tables,
    artifacts: Tables,
    sites: Tables,
}

pub(crate) static MADE: LazyLock<Made> = LazyLock::new(|| {
    #[expect(
        clippy::expect_used,
        reason = "the file is part of the program, and tests read it"
    )]
    serde_json::from_str(include_str!("../../../contracts/accounts.json")).expect("the tables")
});

/// How long to wait for a lock while the tables are made.
const PREPARE_WAIT: Duration = Duration::from_secs(10);

/// Makes the files of all that a site keeps about its accounts in `folder`, and the tables they
/// lack.
///
/// # Errors
///
/// One of them cannot be made or read: its name, and why. Those before it are made.
pub fn prepare(folder: &Path) -> Result<(), (PathBuf, anyhow::Error)> {
    let all = [
        ("access", &MADE.access),
        ("devices", &MADE.devices),
        ("usage", &MADE.usage),
        ("artifacts", &MADE.artifacts),
        ("consent", &MADE.consent),
        ("sites", &MADE.sites),
    ];
    for (name, tables) in all {
        let file = folder.join(format!("{name}.sqlite3"));
        let db = Db::new(file.clone(), PREPARE_WAIT);
        let made = db.prepare(tables).and_then(|()| {
            db.narrow();
            match name {
                // HTML that comes to the artifacts from now on is no page (ADR 0085).
                "artifacts" => db.change(|db| {
                    let none = "SELECT ? WHERE NOT EXISTS (SELECT 1 FROM built_since)";
                    db.execute(&format!("INSERT INTO built_since {none}"), [clock()])?;
                    Ok(())
                }),
                _ => Ok(()),
            }
        });
        made.map_err(|why| (file, why))?;
    }
    Ok(())
}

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

    /// Makes the file, private, and what it lacks of its tables. All of that is there or none.
    ///
    /// Before anything else of this process opens the file: closing it here ends its locks.
    pub(crate) fn prepare(&self, made: &Tables) -> anyhow::Result<()> {
        if let Some(folder) = self.file.parent() {
            DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(folder)?;
        }
        let mut new = OpenOptions::new();
        match new
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&self.file)
        {
            Err(error) if error.kind() != ErrorKind::AlreadyExists => return Err(error.into()),
            _ => {}
        }
        self.write_ahead()?;
        self.change(|db| {
            for statement in &made.tables {
                db.execute_batch(statement)?;
            }
            for [table, column, what] in &made.columns {
                if !db.column_exists(None, table.as_str(), column.as_str())? {
                    db.execute_batch(&format!("ALTER TABLE {table} ADD COLUMN {column} {what}"))?;
                }
            }
            Ok(())
        })
    }

    /// Has readers and one writer work side by side. For the first switch of a new file `SQLite`
    /// needs the file for itself, and does not wait for that as it does for other locks.
    fn write_ahead(&self) -> anyhow::Result<()> {
        let info = std::fs::metadata(&self.file)?;
        let db = self.open((info.dev(), info.ino()))?;
        let until = Instant::now() + self.patience;
        loop {
            match db.pragma_update(None, "journal_mode", "WAL") {
                Err(busy)
                    if busy.sqlite_error_code() == Some(rusqlite::ErrorCode::DatabaseBusy)
                        && Instant::now() < until =>
                {
                    std::thread::sleep(AGAIN);
                }
                done => return Ok(done?),
            }
        }
    }

    /// Takes the rights of others away, where that is possible.
    pub(crate) fn narrow(&self) {
        let _ = std::fs::set_permissions(&self.file, Permissions::from_mode(0o600));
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
        // Never made here: only `prepare` makes one.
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

#[cfg(test)]
mod tests {
    use jarvis_records::bytes::{base64url, hashed, token};

    use super::{trials::Kept, *};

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
