//! Keeps others out of a folder while a file in it is looked at once more and replaced, added to or
//! deleted.
//!
//! Each program of Jarvis takes this lock for that, those in Python too (`jarvis.files.alone_in`), so
//! of two changes the second sees the first. One that ends lets go of it.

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
    let start = Instant::now();
    loop {
        match flock(&held, FlockOperation::NonBlockingLockExclusive) {
            Ok(()) => return Some(Alone(Some(held))),
            Err(Errno::WOULDBLOCK | Errno::INTR) if start.elapsed() >= wait => return None,
            Err(Errno::WOULDBLOCK | Errno::INTR) => sleep(AGAIN),
            Err(_) => return Some(Alone(None)),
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
        assert!(alone(&folder, Duration::ZERO).is_some());
        fs::remove_dir(path).unwrap();
    }
}
