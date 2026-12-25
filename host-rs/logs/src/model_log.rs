//! The model server's own log, kept from growing for ever, as `jarvis_host/stratalog.py` does it.
//!
//! The model server appends to the file for as long as it runs. Once the file is large, its newest part
//! is copied into the folder of the day, where it is deleted like every log, and the file is emptied.
//! A line written between the last copy and that is lost.

use std::{
    fs::{self, File, TryLockError},
    io::{self, Seek as _, SeekFrom},
    path::Path,
};

use jarvis_system::folder::private_folder;
use jiff::ZonedDateTime;
use rustix::fs::{CWD, Mode, OFlags, openat};

/// Copies the newest `full` bytes of `file` to today's folder in `logs`, and empties it. Returns how
/// large it was, or 0 when it is not larger than `full` or another process moves it.
///
/// # Errors
///
/// It could not be opened, copied or emptied, and stays as it is.
pub fn moved(file: &Path, logs: &Path, full: u64) -> io::Result<u64> {
    let open = |path: &Path, flags: OFlags| {
        let flags = flags | OFlags::NOFOLLOW | OFlags::CLOEXEC;
        openat(CWD, path, flags, Mode::from_raw_mode(0o600)).map(File::from)
    };
    let mut old = open(file, OFlags::RDWR)?;
    match old.try_lock() {
        Err(TryLockError::WouldBlock) => return Ok(0),
        locked => locked?,
    }
    let size = old.metadata()?.len();
    if size <= full {
        old.unlock()?; // closed only, a program that starts just now could still hold it
        return Ok(0);
    }
    let now = ZonedDateTime::now();
    let folder = logs.join(now.date().to_string());
    private_folder(logs)?;
    private_folder(&folder)?;
    let kept = folder.join(format!("{}-strata.log", now.strftime("%H-%M-%S")));
    let mut new = open(&kept, OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL)?;
    let copied = old
        .seek(SeekFrom::Start(size - full))
        .and_then(|_| io::copy(&mut old, &mut new)); // what comes meanwhile, too
    if let Err(error) = copied {
        let _ = fs::remove_file(&kept); // a full disk
        return Err(error);
    }
    old.set_len(0)?;
    old.unlock()?;
    Ok(size)
}
