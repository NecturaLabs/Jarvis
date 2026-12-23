//! The private SQLite file: its checks, its tables, and the copy made before the first change.
use crate::{Error, rules};
use jarvis_contracts::{Json, MEMORY, TEXTS};
use rusqlite::{Connection, MAIN_DB, OpenFlags};
use std::{
    fs::{self, Metadata},
    io::{self, Read as _, Write as _},
    os::raw::c_int,
    path::{Path, PathBuf},
    sync::Arc,
    time::{Duration, SystemTime},
};

/// Why the file is refused, in the words Python has.
pub const FILE: Json = TEXTS.at("memory_file");
/// The version of the tables; no file has another yet.
const SCHEMA: i64 = MEMORY.at("version").whole() as i64;
/// Marks a file that this store has changed ("JMEM"), so that only its first change makes a copy.
/// Nothing else reads it.
const MARK: i64 = 0x4a4d_454d;
/// How long the copy stays when no memory is forgotten or corrected.
const BACKUP_KEPT: Duration =
    Duration::from_secs(MEMORY.at("backup_kept_days").whole() as u64 * DAY);
const DAY: u64 = 24 * 3600;
/// Marks the copy as one ("JMCP"), in the header where SQLite keeps the number of a program.
const COPY_MARK: u32 = MEMORY.at("backup_mark").whole() as u32;
const HEADER: usize = 100;
const ID: std::ops::Range<usize> = 68..72;
const TOKENIZER: &str = MEMORY.at("tokenizer").words();
const TABLES: [&str; 8] = MEMORY.at("tables").list();

/// Asked now and then during a call: whether nobody waits for it any more.
pub type Stopped = Arc<dyn Fn() -> bool + Send + Sync>;
/// How many steps SQLite takes between two looks, some millionths of a second each.
const STEPS: c_int = 1_000;

/// What a transaction is for.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Use {
    Read,
    /// It adds to what is kept or notes a use.
    Add,
    /// It takes words out, so no copy of them is made first.
    Remove,
}

/// Where the file really is: with the links and dots above it resolved, and none at the file.
///
/// A store looks this up once. The file, its copy and SQLite's own files beside it are then in one
/// folder, also when a link above them is turned meanwhile. What is not there yet stays as named.
#[cfg(unix)]
pub fn real(path: &Path) -> PathBuf {
    let (Some(folder), Some(name)) = (path.parent(), path.file_name()) else {
        return path.to_owned();
    };
    let folder = if folder.as_os_str().is_empty() {
        Path::new(".")
    } else {
        folder
    };
    let found = folder.canonicalize();
    found.unwrap_or_else(|_| real(folder)).join(name)
}

#[cfg(not(unix))]
pub fn real(path: &Path) -> PathBuf {
    path.to_owned()
}

/// The copy of the file as it was before this store changed it.
pub fn backup(path: &Path) -> PathBuf {
    let mut name = path.file_name().unwrap_or_default().to_owned();
    name.push(MEMORY.at("backup").words());
    path.with_file_name(name)
}

/// Why the copy could not be deleted.
pub enum Left {
    /// Another file has its name, which Jarvis did not make.
    Foreign,
    Failed(io::Error),
}

impl From<io::Error> for Left {
    fn from(error: io::Error) -> Self {
        Self::Failed(error)
    }
}

/// The status of the copy, none when there is none. A file is only taken for the copy by the mark in
/// it. An empty one is a copy that was cut off before its first byte.
fn copied(path: &Path) -> Result<Option<Metadata>, Left> {
    let copy = backup(path);
    let found = match copy.symlink_metadata() {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        found => found?,
    };
    if !found.is_file() {
        return Err(Left::Foreign);
    }
    let mut start = [0; HEADER];
    let is_ours = found.len() == 0
        || fs::File::open(&copy)?.read_exact(&mut start).is_ok()
            && start.starts_with(b"SQLite format 3\0")
            && start[ID] == COPY_MARK.to_be_bytes();
    if is_ours {
        Ok(Some(found))
    } else {
        Err(Left::Foreign)
    }
}

/// Delete the copy, which may hold words that are to be gone.
pub fn drop_backup(path: &Path) -> Result<(), Left> {
    match copied(path)?.map(|_| fs::remove_file(backup(path))) {
        Some(Err(error)) if error.kind() != io::ErrorKind::NotFound => Err(error.into()),
        _ => Ok(()),
    }
}

fn refused(why: Json) -> Error {
    Error::File(why.words().to_owned())
}

fn failed(what: &str) -> impl Fn(io::Error) -> Error {
    move |error| Error::File(format!("the memory {what} ({})", error.kind()))
}

/// Make the file's folder private again when it was widened, and refuse another user's.
fn check_folder(folder: &Path) -> Result<bool, Error> {
    let found = match folder.metadata() {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(false),
        found => found.map_err(failed("folder could not be read"))?,
    };
    if !found.is_dir() || !own(&found) {
        return Err(refused(FILE.at("folder")));
    }
    #[cfg(unix)]
    if wide(&found) {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(folder, fs::Permissions::from_mode(0o700))
            .map_err(failed("folder could not be made private"))?;
    }
    Ok(true)
}

#[cfg(unix)]
fn own(found: &Metadata) -> bool {
    use std::os::unix::fs::MetadataExt;
    found.uid() == rustix::process::geteuid().as_raw()
}

#[cfg(not(unix))]
fn own(_: &Metadata) -> bool {
    true
}

/// Whether others have a right to it.
#[cfg(unix)]
fn wide(found: &Metadata) -> bool {
    use std::os::unix::fs::MetadataExt;
    found.mode() & 0o077 != 0
}

#[cfg(not(unix))]
fn wide(_: &Metadata) -> bool {
    false
}

/// The file's status, once it is known to be the user's own private file. None when there is none.
fn check(path: &Path) -> Result<Option<Metadata>, Error> {
    if !check_folder(path.parent().unwrap_or(path))? {
        return Ok(None);
    }
    let found = match path.symlink_metadata() {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        found => found.map_err(failed("file could not be read"))?,
    };
    if found.is_symlink() {
        return Err(refused(FILE.at("link")));
    }
    if !found.is_file() || !own(&found) {
        return Err(refused(FILE.at("owner")));
    }
    if wide(&found) {
        return Err(refused(FILE.at("private")));
    }
    Ok(Some(found))
}

/// Make an empty file that only the user can read, and the folders above it. Whatever is at its name
/// already stays, a link too.
fn create(path: &Path) -> io::Result<fs::File> {
    let mut folders = fs::DirBuilder::new();
    folders.recursive(true);
    let mut file = fs::OpenOptions::new();
    file.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
        folders.mode(0o700);
        file.mode(0o600);
    }
    folders.create(path.parent().unwrap_or(path))?;
    file.open(path)
}

/// Whether the file at `path`, a `real` one, is still the one that was checked.
#[cfg(unix)]
fn unchanged(path: &Path, checked: &Metadata) -> bool {
    use std::os::unix::fs::MetadataExt;
    let is_it = |found: &Metadata| (found.dev(), found.ino()) == (checked.dev(), checked.ino());
    // SQLite opened the name by itself. On Linux what this process has open on it is looked at too,
    // since the file could have been put back at its name.
    #[cfg(target_os = "linux")]
    if let Ok(entries) = fs::read_dir("/proc/self/fd") {
        let on_it = |entry: &fs::DirEntry| fs::read_link(entry.path()).is_ok_and(|to| to == path);
        let mut held = false;
        for entry in entries.flatten().filter(on_it) {
            let Ok(found) = fs::metadata(entry.path()) else {
                continue; // closed meanwhile
            };
            if !on_it(&entry) {
                continue; // another thread's, closed and its number used again
            }
            if !is_it(&found) {
                return false;
            }
            held = true;
        }
        return held;
    }
    path.symlink_metadata().is_ok_and(|found| is_it(&found))
}

#[cfg(not(unix))]
fn unchanged(path: &Path, _: &Metadata) -> bool {
    path.symlink_metadata().is_ok_and(|found| found.is_file())
}

/// Run `work` in one transaction on the file, which is opened for it and closed again. None when
/// nothing was ever kept, unless `work` adds something. `path` is a `real` one: SQLite is told to
/// follow no link, anywhere in it. Once `stop` says so, a call ends without a change, unless the
/// change was made by then.
pub fn open<T>(
    path: &Path,
    what: Use,
    wait: Duration,
    stop: Option<&Stopped>,
    work: impl FnOnce(&Connection) -> Result<T, Error>,
) -> Result<Option<T>, Error> {
    if stop.is_some_and(|stop| stop()) {
        return Err(Error::Stopped); // it does not wait for a file that another program has
    }
    let checked = match check(path)? {
        Some(checked) => checked,
        None if what != Use::Add => return Ok(None),
        None => {
            match create(path) {
                // The other program made it just now.
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
                made => drop(made.map_err(failed("file could not be made"))?),
            }
            check(path)?.ok_or_else(|| refused(FILE.at("gone")))?
        }
    };
    #[cfg(test)]
    crate::tests::reached("checked");
    // A copy dated in the future says nothing of its age, so it goes too.
    let old = |copy: Metadata| {
        let (now, day) = (SystemTime::now(), Duration::from_secs(DAY));
        copy.modified().is_ok_and(|made| {
            made > now + day || now.duration_since(made).is_ok_and(|age| age > BACKUP_KEPT)
        })
    };
    if copied(path).is_ok_and(|copy| copy.is_some_and(old)) {
        let _ = drop_backup(path); // tried again with the next use
    }
    // Without CREATE no file is made: at this name there may by now be a link to where none is yet.
    let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NOFOLLOW;
    let mut db = Connection::open_with_flags(path, flags)?;
    #[cfg(test)]
    crate::tests::watch(&mut db);
    db.busy_timeout(wait)?;
    if let Some(stop) = stop.cloned() {
        db.progress_handler(STEPS, Some(move || stop()))?;
    }
    db.execute_batch("PRAGMA trusted_schema = OFF")?;
    db.query_row("PRAGMA schema_version", [], |_| Ok(()))?; // it reads the header now
    if !unchanged(path, &checked) {
        return Err(refused(FILE.at("swapped")));
    }
    // What is deleted is wiped, not left free, and a write-ahead log would keep a changed page's old
    // bytes beside the file.
    db.execute_batch("PRAGMA secure_delete = ON; PRAGMA temp_store = MEMORY")?;
    let mode: String = db.query_row("PRAGMA journal_mode = delete", [], |row| row.get(0))?;
    if mode != "delete" {
        let why = FILE.at("journal").words();
        return Err(Error::File(why.replace("{mode}", &mode)));
    }
    // An error drops the handle, which rolls back.
    db.execute_batch(match what {
        Use::Read => "BEGIN",
        _ => "BEGIN IMMEDIATE",
    })?;
    let version: i64 = db.query_row("PRAGMA user_version", [], |row| row.get(0))?;
    if version > SCHEMA {
        return Err(refused(FILE.at("newer")));
    }
    if version == 0 {
        if what == Use::Read {
            return Ok(None); // made by the other program just now, not yet filled
        }
        db.execute_batch(&TABLES.join(";\n"))?;
        db.pragma_update(None, "user_version", SCHEMA)?;
    }
    if what != Use::Read {
        let mark: i64 = db.query_row("PRAGMA application_id", [], |row| row.get(0))?;
        if mark != MARK {
            if version != 0 && what == Use::Add {
                copy(&mut db, path)?;
            }
            db.pragma_update(None, "application_id", MARK)?;
        }
    }
    let done = work(&db)?;
    #[cfg(test)]
    crate::tests::reached("done");
    if stop.is_some_and(|stop| stop()) {
        return Err(Error::Stopped);
    }
    // From here on the change is made whole.
    db.progress_handler(0, None::<fn() -> bool>)?;
    db.execute_batch("COMMIT")?;
    Ok(Some(done))
}

/// Copy the file as it is, under the lock, before this store changes it for the first time.
///
/// SQLite gives the bytes itself. Its backup would wait for ever for the lock that `db` holds, and
/// with a second handle on the file that is closed again, the system would drop that lock.
fn copy(db: &mut Connection, path: &Path) -> Result<(), Error> {
    match drop_backup(path) {
        // Not Jarvis's to replace. The change is made without a copy, as after one was forgotten.
        Err(Left::Foreign) => return Ok(()),
        Err(Left::Failed(error)) => return Err(uncopied(path)(error)),
        Ok(()) => {}
    }
    let mut bytes = db.serialize(MAIN_DB)?.to_vec();
    bytes[ID].copy_from_slice(&COPY_MARK.to_be_bytes());
    let made = create(&backup(path)).and_then(|mut file| {
        file.write_all(&bytes)?;
        #[cfg(test)]
        crate::tests::cut()?;
        file.sync_all()
    });
    made.map_err(uncopied(path))
}

/// Leaves no half of a copy.
fn uncopied(path: &Path) -> impl Fn(io::Error) -> Error {
    move |error| {
        let _ = drop_backup(path);
        failed("file could not be copied before its first change")(error)
    }
}

/// Make the temporary tables that split a text into words exactly as the index does.
pub fn scratch(db: &Connection) -> rusqlite::Result<()> {
    db.execute_batch(&format!(
        "CREATE VIRTUAL TABLE IF NOT EXISTS temp.asked USING fts5(words, tokenize='{TOKENIZER}');
         CREATE VIRTUAL TABLE IF NOT EXISTS temp.asked_vocab USING fts5vocab('temp', 'asked', 'row');
         CREATE VIRTUAL TABLE IF NOT EXISTS temp.asked_where
             USING fts5vocab('temp', 'asked', 'instance');
         CREATE VIRTUAL TABLE IF NOT EXISTS temp.memory_column
             USING fts5vocab('main', 'memory_words', 'col');"
    ))
}

/// How long a call waits for the other program that has the file.
pub const WAIT: Duration = Duration::from_secs(rules::LOCK_WAIT_S);
