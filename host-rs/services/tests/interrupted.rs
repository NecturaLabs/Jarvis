//! Ctrl+C ends a wait and not the program. By itself, for the signal goes to the whole process.

use std::{
    sync::atomic::Ordering,
    thread,
    time::{Duration, Instant},
};

use jarvis_services::loading::interrupted;
use rustix::process::{Signal, getpid, kill_process};

#[test]
fn the_signal_is_seen_and_ends_nothing() {
    let pressed = interrupted();
    assert!(!pressed.load(Ordering::Relaxed));
    kill_process(getpid(), Signal::INT).unwrap();
    let until = Instant::now() + Duration::from_secs(10);
    while !pressed.load(Ordering::Relaxed) && Instant::now() < until {
        thread::sleep(Duration::from_millis(5));
    }
    assert!(pressed.load(Ordering::Relaxed));
}
