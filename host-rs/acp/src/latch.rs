//! Something that happens once and is waited for, and the threads that are at work.

use std::{
    panic::{AssertUnwindSafe, catch_unwind},
    sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError},
    thread,
    time::{Duration, Instant},
};

/// The lock, also after a thread failed while it held it.
pub fn lock<T: ?Sized>(what: &Mutex<T>) -> MutexGuard<'_, T> {
    what.lock().unwrap_or_else(PoisonError::into_inner)
}

/// It is set once and stays set.
#[derive(Default)]
pub struct Latch {
    is_set: Mutex<bool>,
    changed: Condvar,
}

impl Latch {
    pub fn set(&self) {
        *lock(&self.is_set) = true;
        self.changed.notify_all();
    }

    pub fn is_set(&self) -> bool {
        *lock(&self.is_set)
    }

    /// Waits until it is set, or for so long.
    pub fn wait(&self, most: Duration) {
        let held = lock(&self.is_set);
        let _ = self
            .changed
            .wait_timeout_while(held, most, |is_set| !*is_set);
    }
}

/// Counts the threads that are at work.
#[derive(Default)]
pub struct Crew {
    at_work: Mutex<usize>,
    fewer: Condvar,
}

impl Crew {
    /// Runs `work` on a thread of its own. False when there is none to be had.
    pub fn start(self: &Arc<Self>, name: &str, work: impl FnOnce() + Send + 'static) -> bool {
        *lock(&self.at_work) += 1;
        let done = Done(Arc::clone(self));
        let thread = thread::Builder::new().name(name.into());
        let run = move || {
            let _done = done;
            let _ = catch_unwind(AssertUnwindSafe(work)); // the log has where it was
        };
        thread.spawn(run).is_ok()
    }

    /// Waits for all of them, but no longer than this in all.
    pub fn wait(&self, most: Duration) {
        let until = Instant::now() + most;
        let mut at_work = lock(&self.at_work);
        while *at_work > 0 {
            let left = until.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return;
            }
            let waited = self.fewer.wait_timeout(at_work, left);
            at_work = waited.unwrap_or_else(PoisonError::into_inner).0;
        }
    }
}

struct Done(Arc<Crew>);

impl Drop for Done {
    fn drop(&mut self) {
        *lock(&self.0.at_work) -= 1;
        self.0.fewer.notify_all();
    }
}
