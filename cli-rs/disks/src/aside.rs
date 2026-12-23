//! Work beside, for calls of the system that nothing can end.

use std::{
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc::{self, Receiver},
    },
    thread::Builder,
    time::Instant,
};

/// How much may run or hang at once. What hangs is left behind, and with this much of it nothing more is begun.
const MOST: usize = 256;
static RUNNING: AtomicUsize = AtomicUsize::new(0);

struct Running;

impl Drop for Running {
    fn drop(&mut self) {
        RUNNING.fetch_sub(1, Ordering::AcqRel);
    }
}

pub struct Work<T>(Option<Receiver<T>>);

pub fn begin<T: Send + 'static>(work: impl FnOnce() -> T + Send + 'static) -> Work<T> {
    let before = RUNNING.fetch_add(1, Ordering::AcqRel);
    let running = Running;
    if before >= MOST {
        return Work(None);
    }
    let (send, done) = mpsc::channel();
    let work = move || {
        let _running = running;
        let _ = send.send(work());
    };
    Work(Builder::new().spawn(work).ok().map(|_| done))
}

impl<T> Work<T> {
    /// What it came to, or nothing when it is not done by then or failed.
    pub fn by(self, until: Instant) -> Option<T> {
        let left = until.saturating_duration_since(Instant::now());
        self.0?.recv_timeout(left).ok()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn what_hangs_is_left_behind_and_ends_for_good_when_there_is_too_much_of_it() {
        let soon = || Instant::now() + Duration::from_millis(50);
        let long = || Instant::now() + Duration::from_secs(20);
        assert_eq!(begin(|| 1).by(long()), Some(1));
        assert_eq!(begin(|| panic!("made to fail")).by(long()), None::<()>);
        let hanging: Vec<_> = (0..MOST)
            .map(|_| {
                let (go, wait) = mpsc::channel::<()>();
                (go, begin(move || wait.recv().is_ok()))
            })
            .collect();
        assert_eq!(begin(|| 1).by(soon()), None);
        drop(hanging);
        let until = long();
        while begin(|| 1).by(long()).is_none() {
            assert!(Instant::now() < until);
        }
    }
}
