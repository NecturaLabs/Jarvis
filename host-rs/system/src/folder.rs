//! Private folders for one piece of work, removed with it.
//!
//! Hostile code may write in one, also while it is removed here. So nothing in it is reached by its path:
//! what was a folder a moment ago can be a link to one of the user's.

use std::{
    ffi::{CString, OsStr},
    fs::{self, DirBuilder, File, Permissions, TryLockError},
    io,
    os::{
        fd::{AsFd, AsRawFd as _, OwnedFd},
        unix::{
            ffi::OsStrExt as _,
            fs::{DirBuilderExt as _, MetadataExt as _, PermissionsExt as _},
        },
    },
    path::{Path, PathBuf},
    thread,
    time::{Duration, Instant, SystemTime},
};

use rustix::{
    fs::{AtFlags, CWD, Dir, Mode, OFlags, openat, renameat, unlinkat},
    process::geteuid,
};

/// The part of a private folder that its work gets to see.
const INNER: &str = "job";
/// How long the removal of a folder may keep the one who asks for it. A thread of its own does the rest.
const SOON: Duration = Duration::from_secs(1);
/// How long that thread goes on, should something in the folder keep making more.
const LONGEST: Duration = Duration::from_secs(60);

/// Makes a folder that only the user may enter, and those on the way to it.
pub fn make(folder: &Path) -> io::Result<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(folder)
}

/// Makes a folder that only the user may enter, with those above it, and takes the rights of others
/// away from one that is there. Somebody else's stays as it is.
pub fn private_folder(folder: &Path) -> io::Result<()> {
    make(folder)?;
    let found = fs::metadata(folder)?;
    if found.uid() == geteuid().as_raw() && found.mode() & 0o077 != 0 {
        fs::set_permissions(folder, Permissions::from_mode(0o700))?;
    }
    Ok(())
}

/// A new folder with a name of its own. It goes, with all in it, when this is dropped.
///
/// The work gets a folder inside of it. What runs there can change the rights and the age of that one,
/// but not those that a sweep goes by.
#[derive(Debug)]
pub struct Private {
    outer: PathBuf,
    inner: PathBuf,
    /// The outer folder, locked for as long as it is in use, so that no sweep takes it for a leftover.
    /// The lock goes with the program.
    _held: File,
}

impl Private {
    /// Makes it in `within`, with a name that starts with `prefix`.
    pub fn new(within: &Path, prefix: &str) -> io::Result<Self> {
        let private = |path: &Path| DirBuilder::new().mode(0o700).create(path);
        loop {
            let outer = within.join(format!("{prefix}{:016x}", chance()?));
            match private(&outer) {
                Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
                made => {
                    made?;
                    let held = File::open(&outer)?;
                    // Not every disk can lock. Its age still says enough there.
                    let _ = held.lock_shared();
                    let inner = outer.join(INNER);
                    private(&inner)?;
                    return Ok(Self {
                        outer,
                        inner,
                        _held: held,
                    });
                }
            }
        }
    }

    pub fn path(&self) -> &Path {
        &self.inner
    }
}

impl Drop for Private {
    fn drop(&mut self) {
        remove(&self.outer);
    }
}

/// A number that nobody can know before.
pub(crate) fn chance() -> io::Result<u64> {
    getrandom::u64().map_err(io::Error::other)
}

/// Removes a folder and all in it, also what a program made to be in the way: folders that nobody may
/// look into, or thousands in one another. A link stays.
pub fn remove(folder: &Path) {
    if remove_within(folder, SOON) {
        return;
    }
    let folder = folder.to_owned();
    let rest = thread::Builder::new().name("jarvis-folder".into());
    let _ = rest.spawn(move || remove_within(&folder, LONGEST));
}

/// Whether it was done in time. What it could not remove by then stays for the next sweep.
fn remove_within(folder: &Path, time: Duration) -> bool {
    let until = Instant::now() + time;
    if let Some(top) = enter(CWD, folder.as_os_str()) {
        while raise(&top, until) {
            if Instant::now() >= until {
                return false;
            }
        }
    }
    let _ = fs::remove_dir(folder);
    true
}

/// Removes the files in the open folder `top` and in its folders, and moves up what folders those hold.
/// So nothing is ever more than two deep. Whether there is more to do.
fn raise(top: &OwnedFd, until: Instant) -> bool {
    let mut more = false;
    for name in folders(top) {
        if Instant::now() >= until {
            return true;
        }
        let Some(folder) = enter(top, OsStr::from_bytes(name.as_bytes())) else {
            continue;
        };
        for name in folders(&folder) {
            // One that nobody may write in cannot be moved.
            let _ = enter(&folder, OsStr::from_bytes(name.as_bytes()));
            let moved =
                chance().map(|chance| renameat(&folder, &name, top, format!("{chance:016x}")));
            more |= matches!(moved, Ok(Ok(())));
        }
        let _ = unlinkat(top, &name, AtFlags::REMOVEDIR);
    }
    more
}

/// What cannot be removed from an open folder as a file: the folders in it.
fn folders(folder: &OwnedFd) -> Vec<CString> {
    let all = Dir::read_from(folder).into_iter().flatten().flatten();
    all.map(|one| one.file_name().to_owned())
        .filter(|name| !matches!(name.as_bytes(), b"." | b".."))
        .filter(|name| unlinkat(folder, name, AtFlags::empty()).is_err())
        .collect()
}

/// Opens the folder `name` of the open folder `at`, and first opens it up. It is never a link.
fn enter(at: impl AsFd, name: &OsStr) -> Option<OwnedFd> {
    let flags = OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let folder = openat(at, name, flags | OFlags::PATH, Mode::empty()).ok()?;
    // This names the open folder itself, whatever stands at its path by now.
    let itself = format!("/proc/self/fd/{}", folder.as_raw_fd());
    let _ = fs::set_permissions(itself, Permissions::from_mode(0o700));
    openat(&folder, ".", flags | OFlags::RDONLY, Mode::empty()).ok()
}

/// Removes the private folders in `within` that a program left which ended before its work did.
pub fn sweep(within: &Path, prefix: &str, older: Duration) {
    let Ok(all) = fs::read_dir(within) else {
        return;
    };
    let now = SystemTime::now();
    for left in all.flatten() {
        let ours = OsStr::as_bytes(&left.file_name()).starts_with(prefix.as_bytes());
        // Neither follows a link.
        let folder = ours
            .then(|| left.metadata().ok())
            .flatten()
            .filter(fs::Metadata::is_dir);
        let since = folder.and_then(|folder| now.duration_since(folder.modified().ok()?).ok());
        if since.is_some_and(|since| since > older) && !is_held(&left.path()) {
            remove(&left.path());
        }
    }
}

/// Whether a program still works in a folder, however old it is by this PC's clock.
fn is_held(folder: &Path) -> bool {
    let flags = OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let folder = openat(CWD, folder, flags, Mode::empty()).map(File::from);
    folder.is_ok_and(|folder| matches!(folder.try_lock(), Err(TryLockError::WouldBlock)))
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::{
        os::unix::fs::symlink,
        sync::atomic::{AtomicBool, Ordering},
    };

    use rustix::fs::{RenameFlags, fchmod, mkdirat, renameat_with};

    use super::*;

    const HOUR: Duration = Duration::from_secs(3600);

    fn place() -> Private {
        Private::new(&std::env::temp_dir(), "jarvis-system-").unwrap()
    }

    fn lock(folder: &Path) {
        fs::set_permissions(folder, Permissions::from_mode(0o000)).unwrap();
    }

    fn make_old(folder: &Path) {
        let folder = File::open(folder).unwrap();
        folder.set_modified(SystemTime::UNIX_EPOCH).unwrap();
    }

    #[test]
    fn a_folder_goes_with_what_a_program_locked_in_it() {
        let place = place();
        let work = Private::new(place.path(), "work-").unwrap();
        let kept = place.path().join("kept");
        fs::write(&kept, "mine").unwrap();
        let locked = work.path().join("a/b");
        fs::create_dir_all(&locked).unwrap();
        fs::write(locked.join("file"), "").unwrap();
        symlink(place.path(), work.path().join("a/out")).unwrap();
        lock(&locked);
        lock(&work.path().join("a"));
        drop(work);
        assert_eq!(fs::read_dir(place.path()).unwrap().count(), 1);
        assert_eq!(fs::read_to_string(kept).unwrap(), "mine");
    }

    /// With a thread's stack or the files it may have open as the limit, such a folder ended the program.
    #[test]
    fn folders_in_one_another_go_however_deep_and_locked() {
        let place = place();
        let work = Private::new(place.path(), "work-").unwrap();
        let mut at = enter(CWD, work.path().as_os_str()).unwrap();
        for _ in 0..20_000 {
            mkdirat(&at, "in", Mode::RWXU).unwrap();
            let inner = enter(&at, OsStr::new("in")).unwrap();
            openat(&at, "file", OFlags::CREATE, Mode::empty()).unwrap();
            fchmod(&at, Mode::empty()).unwrap();
            at = inner;
        }
        drop(work);
        // On a slow disk a thread of its own does the rest.
        let until = Instant::now() + LONGEST;
        let left = || fs::read_dir(place.path()).unwrap().count();
        while left() > 0 && Instant::now() < until {
            thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(left(), 0);
    }

    #[test]
    fn a_removal_ends_in_time_and_the_next_goes_on_with_it() {
        let place = place();
        fs::create_dir_all(place.path().join("left/a/b/c")).unwrap();
        let left = place.path().join("left");
        assert!(!remove_within(&left, Duration::ZERO));
        assert!(remove_within(&left, SOON));
        assert!(!left.exists());
    }

    /// Hostile code puts links to the user's folder in the place of its own while they are removed.
    #[test]
    fn what_is_swapped_for_a_link_during_the_removal_is_not_followed() {
        for _ in 0..30 {
            let place = place();
            let theirs = place.path().join("theirs");
            fs::create_dir_all(theirs.join("sub")).unwrap();
            lock(&theirs.join("sub"));
            for name in 0..50 {
                fs::write(theirs.join(name.to_string()), "mine").unwrap();
            }
            fs::set_permissions(&theirs, Permissions::from_mode(0o755)).unwrap();
            let left = place.path().join("work-1");
            let work = left.join("deeper"); // changes in here leave the age of the folder as it is
            for number in 0..100 {
                let locked = work.join(format!("d{number}/locked"));
                fs::create_dir_all(&locked).unwrap();
                fs::write(locked.join("file"), "").unwrap();
                lock(&locked);
                symlink(&theirs, work.join(format!("l{number}"))).unwrap();
            }
            make_old(&left);
            let over = AtomicBool::new(false);
            thread::scope(|scope| {
                scope.spawn(|| {
                    while !over.load(Ordering::Relaxed) {
                        for number in 0..100 {
                            let [one, other] =
                                ["d", "l"].map(|kind| work.join(format!("{kind}{number}")));
                            let _ = renameat_with(CWD, one, CWD, other, RenameFlags::EXCHANGE);
                        }
                    }
                });
                thread::sleep(Duration::from_millis(5));
                sweep(place.path(), "work-", HOUR);
                over.store(true, Ordering::Relaxed);
            });
            assert_eq!(fs::read_dir(&theirs).unwrap().count(), 51);
            let rights = |path: &Path| fs::metadata(path).unwrap().permissions().mode() & 0o777;
            assert_eq!([rights(&theirs), rights(&theirs.join("sub"))], [0o755, 0]);
        }
    }

    #[test]
    fn a_sweep_takes_what_is_old_and_not_in_use() {
        let place = place();
        let used = Private::new(place.path(), "work-").unwrap();
        for folder in [used.path(), &used.outer] {
            make_old(folder);
        }
        lock(used.path()); // as the code that runs in it can
        let [left, locked, new, other] =
            ["work-left", "work-locked", "work-new", "other"].map(|name| {
                let folder = place.path().join(name);
                fs::create_dir_all(folder.join("in")).unwrap();
                folder
            });
        for folder in [&left, &locked, &other] {
            make_old(folder);
        }
        lock(&locked);
        sweep(place.path(), "work-", HOUR);
        assert_eq!([&left, &locked].map(|folder| folder.exists()), [false; 2]);
        assert_eq!([used.path(), &new, &other].map(Path::exists), [true; 3]);
    }
}
