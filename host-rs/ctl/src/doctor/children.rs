//! What the doctor starts ends with it, also what a program that was stopped had started itself.

use std::{
    fs,
    process::exit,
    sync::atomic::{AtomicBool, Ordering},
    thread,
    time::Duration,
};

use jarvis_services::signals::heard;
use rustix::process::{Pid, Signal, getpid, kill_process, set_child_subreaper};
use signal_hook::{
    consts::{SIGHUP, SIGINT, SIGTERM},
    iterator::Signals,
    low_level::emulate_default_handler,
};

/// One that was started just now is found on the next look.
const LOOKS: usize = 20;
const PAUSE: Duration = Duration::from_millis(5);
/// A signal ends the doctor. What it looked at ended with it, so there is nothing to tell any more.
static STOPPED: AtomicBool = AtomicBool::new(false);

/// While there is one, a process whose parent ended is this program's. All of them end with it, and
/// when a signal ends the doctor.
pub struct Mine;

impl Mine {
    pub fn from_now_on() -> Self {
        let _ = set_child_subreaper(Some(getpid()));
        if let Ok(mut signals) = Signals::new(heard(&[SIGINT, SIGTERM, SIGHUP])) {
            thread::spawn(move || {
                if let Some(signal) = signals.forever().next() {
                    STOPPED.store(true, Ordering::SeqCst);
                    end();
                    let _ = emulate_default_handler(signal);
                    exit(128 + signal);
                }
            });
        }
        Self
    }
}

impl Drop for Mine {
    fn drop(&mut self) {
        end();
        while STOPPED.load(Ordering::SeqCst) {
            thread::park(); // until the signal ends this process
        }
        // Python may go on in this process, with programs of its own.
        let _ = set_child_subreaper(None);
    }
}

fn end() {
    for _ in 0..LOOKS {
        let running: Vec<_> = children().into_iter().filter(|&one| runs(one)).collect();
        if running.is_empty() {
            return;
        }
        for one in running {
            let _ = kill_process(one, Signal::KILL);
        }
        thread::sleep(PAUSE);
    }
}

/// The processes that this one started or was left. Nobody else gets the number of one of them
/// while it is among them.
fn children() -> Vec<Pid> {
    let threads = fs::read_dir("/proc/self/task").into_iter().flatten();
    let listed = threads.flatten().filter_map(|thread| {
        let all = fs::read_to_string(thread.path().join("children")).ok()?;
        let all = all.split_whitespace();
        let all = all.filter_map(|one| Pid::from_raw(one.parse().ok()?));
        Some(all.collect::<Vec<_>>())
    });
    listed.flatten().collect()
}

/// Whether it did not end yet. One that did stays in the list until it is asked how.
fn runs(one: Pid) -> bool {
    let state = fs::read_to_string(format!("/proc/{}/stat", one.as_raw_nonzero()));
    // The name, in brackets, may hold anything.
    let state = state
        .ok()
        .and_then(|state| state.rsplit(") ").next()?.chars().next());
    state.is_some_and(|state| !matches!(state, 'Z' | 'X'))
}
