//! The accounts of Jarvis Web: who may enter, their sign-ins and sessions, and what they used.
//!
//! The web server and `jarvisctl webchat` work on the same files with this. Whoever finds one missing,
//! or without a table, makes that from `contracts/accounts.json`, the Python server too. Whoever reads
//! in order to change takes the write lock first (`Db::change`), here as there, so neither changes a
//! file behind the other's back.

pub mod access;
pub mod site;
#[cfg(any(test, feature = "trials"))]
pub mod trials;
pub mod usage;
pub mod words;

use std::{
    fmt,
    fs::{DirBuilder, Permissions},
    os::unix::fs::{DirBuilderExt as _, MetadataExt as _, PermissionsExt as _},
    path::{Path, PathBuf},
    sync::{LazyLock, Mutex, PoisonError},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use rusqlite::{Connection, OpenFlags, Transaction, TransactionBehavior};
use rustix::{
    fs::{CWD, FileType, Mode, mknodat},
    io::Errno,
};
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
    chats: Tables,
}

/// What one of the files is about.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum About {
    Access,
    Devices,
    Usage,
    Artifacts,
    Consent,
    Sites,
    /// The chats of one account, in its own folder.
    Chats,
}

impl About {
    fn tables(self) -> &'static Tables {
        match self {
            Self::Access => &MADE.access,
            Self::Devices => &MADE.devices,
            Self::Usage => &MADE.usage,
            Self::Artifacts => &MADE.artifacts,
            Self::Consent => &MADE.consent,
            Self::Sites => &MADE.sites,
            Self::Chats => &MADE.chats,
        }
    }
}

/// The file of a profile is a link or something else that is no file, or it cannot be made.
#[derive(Debug)]
pub struct Refused;

impl fmt::Display for Refused {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str("a web profile's database is a link, or cannot be made")
    }
}

impl std::error::Error for Refused {}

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
/// lack. That who signs in is kept only where somebody does.
///
/// # Errors
///
/// One of them cannot be made or read: its name, and why. Those before it are made.
pub fn prepare(folder: &Path, has_accounts: bool) -> Result<(), (PathBuf, anyhow::Error)> {
    let all = [
        ("access", About::Access),
        ("devices", About::Devices),
        ("usage", About::Usage),
        ("artifacts", About::Artifacts),
        ("consent", About::Consent),
        ("sites", About::Sites),
    ];
    for (name, about) in all {
        if about == About::Access && !has_accounts {
            continue;
        }
        let file = folder.join(format!("{name}.sqlite3"));
        let db = Db::of(about, file.clone(), PREPARE_WAIT);
        db.looked_at().map_err(|why| (file, why))?;
    }
    Ok(())
}

/// One SQLite file, with a few open connections to it.
pub struct Db {
    file: PathBuf,
    patience: Duration,
    /// Whether a link in its place is refused: it is a file of a profile.
    unlinked: bool,
    about: Option<About>,
    /// Which file has all its tables.
    ready: Mutex<Option<(u64, u64)>>,
    /// Each with the file it was opened on, which a restored copy may have replaced.
    idle: Mutex<Vec<((u64, u64), Connection)>>,
}

impl Db {
    /// The file about this. What it lacks is made when it is first looked at, and again when another
    /// file has come in its place, as a copy kept from before. So a file is never without a table here.
    pub fn of(about: About, file: PathBuf, patience: Duration) -> Self {
        Self {
            about: Some(about),
            unlinked: about == About::Chats,
            ..Self::new(file, patience)
        }
    }

    /// `patience` is how long to wait for a lock another connection holds.
    pub fn new(file: PathBuf, patience: Duration) -> Self {
        Self {
            file,
            patience,
            unlinked: false,
            about: None,
            ready: Mutex::default(),
            idle: Mutex::default(),
        }
    }

    /// Makes the file, private, and what it lacks of its tables. All of that is there or none.
    pub(crate) fn prepare(&self, made: &Tables) -> anyhow::Result<()> {
        if let Some(folder) = self.file.parent() {
            DirBuilder::new()
                .recursive(true)
                .mode(0o700)
                .create(folder)?;
        }
        // Without opening it: closing it again would end the locks that `SQLite` holds in this process.
        let is_file = FileType::RegularFile;
        match mknodat(CWD, &self.file, is_file, Mode::RUSR | Mode::WUSR, 0) {
            Err(error) if error != Errno::EXIST => return Err(std::io::Error::from(error).into()),
            _ => {}
        }
        let now = self.identity()?;
        self.write_ahead(now)?;
        let work = |db: &Transaction<'_>| {
            for statement in &made.tables {
                db.execute_batch(statement)?;
            }
            for [table, column, what] in &made.columns {
                if !db.column_exists(None, table.as_str(), column.as_str())? {
                    db.execute_batch(&format!("ALTER TABLE {table} ADD COLUMN {column} {what}"))?;
                }
            }
            Ok(())
        };
        self.begin(now, TransactionBehavior::Immediate, work, |()| true)
    }

    /// Which file there is now. One of a profile is no link.
    fn identity(&self) -> anyhow::Result<(u64, u64)> {
        let info = if self.unlinked {
            let info = std::fs::symlink_metadata(&self.file)?;
            anyhow::ensure!(info.is_file(), Refused);
            info
        } else {
            std::fs::metadata(&self.file)?
        };
        Ok((info.dev(), info.ino()))
    }

    /// Which file there is now, with all its tables.
    fn looked_at(&self) -> anyhow::Result<(u64, u64)> {
        let Some(about) = self.about else {
            return self.identity();
        };
        // Held until the tables are there.
        let mut ready = self.ready.lock().unwrap_or_else(PoisonError::into_inner);
        if let Ok(now) = self.identity()
            && *ready == Some(now)
        {
            return Ok(now);
        }
        self.prepare(about.tables()).map_err(|error| {
            let is_of_disk = self.unlinked && error.is::<std::io::Error>();
            if is_of_disk { Refused.into() } else { error }
        })?;
        if !self.unlinked {
            self.narrow();
        }
        let now = self.identity()?;
        if about == About::Artifacts {
            // HTML that comes to the artifacts from now on is no page (ADR 0085).
            let since = |db: &Transaction<'_>| {
                let none = "SELECT ? WHERE NOT EXISTS (SELECT 1 FROM built_since)";
                db.execute(&format!("INSERT INTO built_since {none}"), [clock()])?;
                Ok(())
            };
            self.begin(now, TransactionBehavior::Immediate, since, |()| true)?;
        }
        *ready = Some(now);
        Ok(now)
    }

    /// Has readers and one writer work side by side. For the first switch of a new file `SQLite`
    /// needs the file for itself, and does not wait for that as it does for other locks.
    fn write_ahead(&self, now: (u64, u64)) -> anyhow::Result<()> {
        let db = self.open(now)?;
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
        self.begin(
            self.looked_at()?,
            TransactionBehavior::Immediate,
            work,
            Result::is_ok,
        )
    }

    fn with<T>(
        &self,
        how: TransactionBehavior,
        work: impl FnOnce(&Transaction<'_>) -> rusqlite::Result<T>,
    ) -> anyhow::Result<T> {
        self.begin(self.looked_at()?, how, |db| Ok(work(db)?), |_| true)
    }

    fn begin<T>(
        &self,
        now: (u64, u64),
        how: TransactionBehavior,
        work: impl FnOnce(&Transaction<'_>) -> anyhow::Result<T>,
        is_kept: impl FnOnce(&T) -> bool,
    ) -> anyhow::Result<T> {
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
        let chats = |file: &Path| Db::of(About::Chats, file.to_owned(), patience);
        let refused = count(&chats(&linked.0)).unwrap_err();
        assert!(refused.is::<Refused>());
        assert_eq!(count(&chats(&kept.0)).unwrap(), 0);
        std::fs::remove_file(&kept.0).unwrap();
        assert!(count(&db).is_err());
        assert!(!kept.0.exists());
    }

    #[test]
    fn a_file_gets_what_it_lacks_whenever_another_has_come_in_its_place() {
        let kept = Kept(std::env::temp_dir().join(format!("{}.sqlite3", token().unwrap())));
        let folder = kept.0.with_extension("folder");
        let nowhere = Kept(folder.join("gone.sqlite3"));
        std::os::unix::fs::symlink(&nowhere.0, &kept.0).unwrap();
        let patience = Duration::from_secs(5);
        let refused = |db: &Db| db.read(|_| Ok(())).unwrap_err().is::<Refused>();
        let chats = Db::of(About::Chats, kept.0.clone(), patience);
        assert!(refused(&chats));
        assert!(!folder.exists(), "nothing is made where a link leads");
        std::fs::remove_file(&kept.0).unwrap();
        let put = |db: &Db| {
            db.change(|db| db.execute("INSERT INTO chat VALUES ('a', 'b', 1)", []))
                .unwrap()
        };
        let count = |db: &Db| {
            db.read(|db| {
                db.query_row("SELECT COUNT(*) FROM chat_effort, chat", [], |row| {
                    row.get::<_, i64>(0)
                })
            })
            .unwrap()
        };
        assert_eq!(count(&chats), 0);
        let mode = std::fs::metadata(&kept.0).unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
        assert_eq!(put(&chats), 1);
        // A copy from before, put in place while the file is in use, and then none.
        let before =
            Kept::new("CREATE TABLE chat (id TEXT PRIMARY KEY, title TEXT, updated INTEGER)");
        std::fs::rename(&before.0, &kept.0).unwrap();
        for end in ["-wal", "-shm"] {
            let mut name = kept.0.clone().into_os_string();
            name.push(end);
            let _ = std::fs::remove_file(name);
        }
        assert_eq!(count(&chats), 0);
        assert_eq!(put(&chats), 1, "it is a file of its own");
        drop(chats);
        std::fs::write(
            &kept.0,
            b"no database, but as long as the head of one ".repeat(90),
        )
        .unwrap();
        let damaged = Db::of(About::Chats, kept.0.clone(), patience);
        assert!(
            damaged
                .read(|_| Ok(()))
                .is_err_and(|error| !error.is::<Refused>())
        );
        assert!(std::fs::read(&kept.0).unwrap().starts_with(b"no database"));
    }
}
