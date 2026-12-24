//! Work that is waited for only so long.
//!
//! A read of a driver's figure, of a file system or of a process can hang in Linux itself, where nothing can
//! end it. Its thread is then left behind, and the same thing is not begun again until that one comes back:
//! however often it is asked for, it costs one thread and one wait.

use std::{
    collections::BTreeMap,
    sync::{
        Arc, Mutex, PoisonError, Weak,
        mpsc::{self, Receiver, RecvTimeoutError},
    },
    thread::Builder,
    time::{Duration, Instant},
};

/// What did not come back in time, each with what lives as long as its thread.
static HANGING: Mutex<BTreeMap<String, Weak<()>>> = Mutex::new(BTreeMap::new());

/// Work on a thread of its own.
pub struct Work<T> {
    what: String,
    alive: Weak<()>,
    /// Nothing when it was not begun.
    done: Option<Receiver<T>>,
}

/// Begins it, unless the same `what` hangs.
pub fn begin<T: Send + 'static>(
    what: impl Into<String>,
    work: impl FnOnce() -> T + Send + 'static,
) -> Work<T> {
    let what = what.into();
    let running = Arc::new(());
    let alive = Arc::downgrade(&running);
    let hangs = {
        let mut hanging = HANGING.lock().unwrap_or_else(PoisonError::into_inner);
        hanging.retain(|_, thread| thread.strong_count() > 0);
        hanging.contains_key(&what)
    };
    let done = (!hangs).then(|| {
        let (send, done) = mpsc::channel();
        let work = move || {
            let _running = running;
            let _ = send.send(work());
        };
        Builder::new().spawn(work).ok().map(|_| done)
    });
    Work {
        what,
        alive,
        done: done.flatten(),
    }
}

impl<T> Work<T> {
    /// What it came to, or nothing when it is not done by then or failed.
    pub fn by(self, until: Instant) -> Option<T> {
        let left = until.saturating_duration_since(Instant::now());
        let done = self.done?.recv_timeout(left);
        if matches!(done, Err(RecvTimeoutError::Timeout)) {
            let mut hanging = HANGING.lock().unwrap_or_else(PoisonError::into_inner);
            hanging.insert(self.what, self.alive);
        }
        done.ok()
    }
}

/// Whether anything that did not come back in time is still at it. For tests: they share one process, and
/// so what hangs in it.
#[doc(hidden)]
pub fn hangs() -> bool {
    let mut hanging = HANGING.lock().unwrap_or_else(PoisonError::into_inner);
    hanging.retain(|_, thread| thread.strong_count() > 0);
    !hanging.is_empty()
}

/// Does it and waits for it that long.
pub fn within<T: Send + 'static>(
    what: impl Into<String>,
    time: Duration,
    work: impl FnOnce() -> T + Send + 'static,
) -> Option<T> {
    begin(what, work).by(Instant::now() + time)
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
mod tests {
    use super::*;

    const SHORT: Duration = Duration::from_millis(50);
    const LONG: Duration = Duration::from_secs(20);

    #[test]
    fn what_hangs_is_waited_for_once_and_done_again_when_it_came_back() {
        let (go, wait) = mpsc::channel::<()>();
        assert_eq!(within("a", SHORT, move || wait.recv().is_ok()), None);

        let begun = Arc::new(());
        let kept = begun.clone();
        let start = Instant::now();
        assert_eq!(within("a", LONG, move || drop(kept)), None);
        assert!(start.elapsed() < LONG / 2);
        assert_eq!(Arc::strong_count(&begun), 1); // it was not begun
        assert_eq!(within("b", LONG, || 2), Some(2)); // another thing is

        go.send(()).unwrap();
        let until = Instant::now() + LONG;
        while within("a", LONG, || 1).is_none() {
            assert!(Instant::now() < until);
            std::thread::sleep(SHORT);
        }
    }

    #[test]
    fn what_fails_inside_is_nothing_and_may_be_done_again() {
        let failed: Option<()> = within("c", LONG, || panic!("made to fail"));
        assert_eq!(failed, None);
        assert_eq!(within("c", LONG, || 1), Some(1));
    }
}
