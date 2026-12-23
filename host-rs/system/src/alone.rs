//! Keeps others out of a folder while a file in it is looked at once more and replaced, added to or
//! deleted.
//!
//! Each program of Jarvis takes this lock for that, those in Python too (`jarvis.files.alone_in`), so
//! of two changes the second sees the first. One that ends lets go of it.
//!
//! Who needs several takes that of a folder before those of the folders in it, so that no two programs
//! wait for each other. The engine does for its project and the file, in the order of their paths.

use std::{
    os::fd::{AsFd, OwnedFd},
    thread::sleep,
    time::{Duration, Instant},
};

use rustix::{
    fs::{FlockOperation, Mode, OFlags, flock, openat},
    io::Errno,
};

/// How long a change waits for others. They take milliseconds, but a command in an account's sandbox
/// could hold the lock for good.
pub const WAIT: Duration = Duration::from_secs(5);
const AGAIN: Duration = Duration::from_millis(2);

/// A folder that others stay out of until this is dropped. Never take it twice for one folder: the
/// second would wait for the first.
#[must_use]
pub struct Alone(#[expect(dead_code, reason = "closing it lets others in")] Option<OwnedFd>);

/// None when others held the folder all the time. One without locks, such as on some drives of the
/// network, is worked in as before.
pub fn alone(folder: impl AsFd, wait: Duration) -> Option<Alone> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    // An opening of its own: a copy of the caller's would share its lock.
    let Ok(held) = openat(folder, ".", flags, Mode::empty()) else {
        return Some(Alone(None)); // whoever changes something there says why it cannot
    };
    hold(&held, wait).then_some(Alone(Some(held)))
}

/// Holds an open folder until its last descriptor is closed. False when others held it all the time.
#[must_use]
pub fn hold(folder: impl AsFd, wait: Duration) -> bool {
    let start = Instant::now();
    loop {
        match flock(&folder, FlockOperation::NonBlockingLockExclusive) {
            Err(Errno::WOULDBLOCK | Errno::INTR) if start.elapsed() >= wait => return false,
            Err(Errno::WOULDBLOCK | Errno::INTR) => sleep(AGAIN),
            _ => return true, // held, or without locks
        }
    }
}

#[cfg(test)]
mod tests {
    use std::fs::{self, File};

    use super::*;

    #[test]
    fn a_folder_is_held_until_it_is_let_go() {
        let path = std::env::temp_dir().join(format!("jarvis-alone-{}", std::process::id()));
        fs::create_dir(&path).unwrap();
        let folder = File::open(&path).unwrap();
        let held = alone(&folder, Duration::ZERO).unwrap();
        assert!(alone(&folder, AGAIN).is_none());
        drop(held);
        // Another test may start a process just now, which has a copy until its program runs.
        assert!(alone(&folder, WAIT).is_some());
        fs::remove_dir(path).unwrap();
    }

    #[test]
    fn where_there_are_no_locks_the_work_goes_on() {
        let flags = OFlags::PATH | OFlags::DIRECTORY | OFlags::CLOEXEC;
        let folder = rustix::fs::open(std::env::temp_dir(), flags, Mode::empty()).unwrap();
        // Such a descriptor takes no lock, as a disk of the network may not.
        assert!(flock(&folder, FlockOperation::NonBlockingLockExclusive).is_err());
        assert!(hold(&folder, Duration::ZERO));
    }
}
