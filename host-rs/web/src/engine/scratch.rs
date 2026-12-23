//! The workspace's folder for what a command needs only for a while: made when it is missing, and
//! swept now and then. `open_tmp` and `sweep_tmp` of `webchat/workspaces.py` in Rust.

use std::{
    collections::HashMap,
    fs::{Permissions, set_permissions},
    io,
    os::{
        fd::{AsRawFd as _, OwnedFd},
        unix::fs::PermissionsExt as _,
    },
    path::{Path, PathBuf},
    sync::{Mutex, PoisonError},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};

use jarvis_system::alone::WAIT;
use rustix::fs::FileType;

use super::shut::TMP;
use crate::{store::inside::Inside, workspace::change::remove_all};

/// How long what nobody changed stays.
const IDLE: Duration = Duration::from_secs(24 * 60 * 60);
const MOST_BYTES: u64 = 2 * 1024 * 1024 * 1024;
const SWEEP_EVERY: Duration = Duration::from_secs(10 * 60);
/// Entries looked at in one sweep. The rest counts as in use.
const MOST_ENTRIES: usize = 200_000;
/// Folders in one another. Each holds a descriptor while it is looked through.
const DEEPEST: usize = 100;

/// When each workspace was swept last.
#[derive(Default)]
pub struct Scratch(Mutex<HashMap<PathBuf, Instant>>);

impl Scratch {
    /// Opens the folder. A sandbox gets it by this handle, so a link that is put at its name later
    /// is never what it gets.
    pub fn open(&self, workspace: &Path) -> io::Result<OwnedFd> {
        let folder = made(&Inside::root(workspace)?)?;
        if self.is_due(workspace) {
            sweep(&folder, SystemTime::now(), MOST_BYTES)?;
        }
        Ok(folder.into_handle())
    }

    fn is_due(&self, workspace: &Path) -> bool {
        let mut swept = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        swept.retain(|_, at| at.elapsed() < SWEEP_EVERY);
        let is_due = !swept.contains_key(workspace);
        if is_due {
            swept.insert(workspace.to_owned(), Instant::now());
        }
        is_due
    }
}

/// The folder, made when it is missing. Anything else at its name, such as a link that a command
/// left there, is replaced and never followed.
fn made(workspace: &Inside) -> io::Result<Inside> {
    match workspace.step(TMP) {
        Ok(folder) => return Ok(folder),
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) if error.kind() == io::ErrorKind::PermissionDenied => {
            // A command locked it.
            let locked = workspace.handle(TMP)?;
            let itself = format!("/proc/self/fd/{}", locked.as_raw_fd());
            set_permissions(itself, Permissions::from_mode(0o700))?;
            return workspace.step(TMP);
        }
        Err(_) => match workspace.remove(TMP) {
            Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error),
            _ => {}
        },
    }
    workspace.folder(TMP)
}

/// Removes what nobody changed for a day, then the oldest while there is too much. What lies at the
/// top is one thing: a folder stays while anything in it changed. Says how many went.
fn sweep(folder: &Inside, now: SystemTime, most: u64) -> io::Result<usize> {
    let now = seconds(now);
    let mut left = MOST_ENTRIES;
    let mut found = Vec::new();
    for name in folder.names()? {
        let name = name?;
        let (newest, size) = usage(folder, &name, &mut left, DEEPEST).unwrap_or((now, 0));
        found.push((newest, size, name));
    }
    let all = found.len();
    let is_used = |newest: i64| now.saturating_sub(newest) <= seconds_of(IDLE);
    found.retain(|(newest, _, name)| is_used(*newest) || !remove(folder, name));
    found.sort();
    let mut total: u64 = found.iter().map(|(_, size, _)| size).sum();
    found.retain(|(_, size, name)| {
        let goes = total > most && remove(folder, name);
        if goes {
            total -= size;
        }
        !goes
    });
    Ok(all - found.len())
}

/// When something in it changed last, and the bytes it takes. None when that is not all known, so
/// that it counts as in use.
fn usage(above: &Inside, name: &[u8], left: &mut usize, deep: usize) -> Option<(i64, u64)> {
    *left = left.checked_sub(1)?;
    let about = above.info(name).ok()?;
    let (mut newest, mut size) = (about.st_mtime, about.st_blocks.cast_unsigned() * 512);
    if FileType::from_raw_mode(about.st_mode) == FileType::Directory {
        let deep = deep.checked_sub(1)?;
        let folder = above.step(name).ok()?;
        for name in folder.names().ok()? {
            let (changed, more) = usage(&folder, &name.ok()?, left, deep)?;
            newest = newest.max(changed);
            size += more;
        }
    }
    Some((newest, size))
}

fn remove(folder: &Inside, name: &[u8]) -> bool {
    let is_folder = folder
        .info(name)
        .is_ok_and(|about| FileType::from_raw_mode(about.st_mode) == FileType::Directory);
    if is_folder {
        remove_all(folder, name, DEEPEST, WAIT, |_, wait| Ok(wait)).is_ok()
    } else {
        folder.remove(name).is_ok()
    }
}

fn seconds(at: SystemTime) -> i64 {
    at.duration_since(UNIX_EPOCH).map_or(0, seconds_of)
}

fn seconds_of(time: Duration) -> i64 {
    i64::try_from(time.as_secs()).unwrap_or(i64::MAX)
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::symlink};

    use jarvis_system::folder::Private;

    use super::*;

    fn place() -> io::Result<Private> {
        Private::new(&std::env::temp_dir(), "jarvis-web-")
    }

    fn names(folder: &Path) -> io::Result<Vec<String>> {
        let mut names = fs::read_dir(folder)?
            .map(|entry| Ok(entry?.file_name().to_string_lossy().into_owned()))
            .collect::<io::Result<Vec<_>>>()?;
        names.sort();
        Ok(names)
    }

    /// Gives a file or folder an age.
    fn aged(path: &Path, age: Duration) -> io::Result<()> {
        fs::File::open(path)?.set_modified(SystemTime::now() - age)
    }

    #[test]
    fn what_is_at_its_name_is_never_followed() -> io::Result<()> {
        let (place, away) = (place()?, place()?);
        fs::write(away.path().join("kept"), "")?;
        set_permissions(away.path(), Permissions::from_mode(0o755))?;
        let tmp = place.path().join(TMP);
        let scratch = Scratch::default();
        scratch.open(place.path())?;
        assert!(tmp.is_dir());
        // Locked by a command.
        set_permissions(&tmp, Permissions::from_mode(0o000))?;
        scratch.open(place.path())?;
        assert_eq!(names(&tmp)?, [""; 0]);
        fs::remove_dir(&tmp)?;
        symlink(away.path(), &tmp)?;
        scratch.open(place.path())?;
        assert!(!tmp.is_symlink());
        fs::remove_dir(&tmp)?;
        fs::write(&tmp, "a file")?;
        scratch.open(place.path())?;
        assert!(tmp.is_dir());
        assert_eq!(names(away.path())?, ["kept"]);
        let mode = fs::metadata(away.path())?.permissions().mode();
        assert_eq!(mode & 0o777, 0o755);
        Ok(())
    }

    #[test]
    fn what_nobody_used_for_a_day_goes() -> io::Result<()> {
        let (place, away) = (place()?, place()?);
        fs::write(away.path().join("kept"), "")?;
        let old = IDLE + Duration::from_secs(60);
        for (folder, inside) in [("old", old), ("in-use", Duration::ZERO)] {
            let folder = place.path().join(folder);
            fs::create_dir_all(folder.join("deep"))?;
            fs::write(folder.join("deep/file"), "x")?;
            aged(&folder.join("deep/file"), inside)?;
            aged(&folder.join("deep"), old)?;
            aged(&folder, old)?;
        }
        fs::write(place.path().join("new"), "x")?;
        fs::write(place.path().join("file"), "x")?;
        aged(&place.path().join("file"), old)?;
        symlink(away.path(), place.path().join("link"))?;
        let folder = Inside::root(place.path())?;
        let went = sweep(&folder, SystemTime::now(), MOST_BYTES)?;
        assert_eq!(went, 2);
        assert_eq!(names(place.path())?, ["in-use", "link", "new"]);
        // A day later the link goes as itself.
        assert_eq!(sweep(&folder, SystemTime::now() + old, MOST_BYTES)?, 3);
        assert_eq!(names(away.path())?, ["kept"]);
        Ok(())
    }

    #[test]
    fn the_oldest_goes_first_when_there_is_too_much() -> io::Result<()> {
        let place = place()?;
        for (name, minutes) in [("b", 3), ("a", 2), ("c", 1)] {
            let path = place.path().join(name);
            fs::write(&path, vec![1; 64 * 1024])?;
            aged(&path, Duration::from_secs(60 * minutes))?;
        }
        let folder = Inside::root(place.path())?;
        assert_eq!(sweep(&folder, SystemTime::now(), 140 * 1024)?, 1);
        assert_eq!(names(place.path())?, ["a", "c"]);
        Ok(())
    }

    #[test]
    fn a_folder_that_goes_very_deep_counts_as_in_use() -> io::Result<()> {
        let place = place()?;
        fs::create_dir_all(place.path().join("deep/").join("d/".repeat(DEEPEST)))?;
        let folder = Inside::root(place.path())?;
        assert_eq!(sweep(&folder, SystemTime::now(), 0)?, 0);
        Ok(())
    }

    #[test]
    fn a_workspace_is_swept_when_its_folder_is_opened() -> io::Result<()> {
        let place = place()?;
        let old = place.path().join(TMP).join("old");
        let scratch = Scratch::default();
        for is_swept in [true, false] {
            fs::create_dir_all(&old)?;
            aged(&old, IDLE + Duration::from_secs(60))?;
            scratch.open(place.path())?;
            assert_ne!(old.exists(), is_swept);
        }
        Ok(())
    }

    #[test]
    fn a_workspace_is_swept_now_and_then() {
        let scratch = Scratch::default();
        let (one, other) = (Path::new("/one"), Path::new("/other"));
        assert!(scratch.is_due(one));
        assert!(!scratch.is_due(one));
        assert!(scratch.is_due(other));
    }
}
