//! What this program says to the log: nothing a client sent, all in one place.

use std::panic::PanicHookInfo;

/// Says that a request ended without an answer after it had changed something.
pub fn unfinished(path: &str, error: &anyhow::Error) {
    eprintln!("jarvis-web: {path} was not finished: {error:#}");
}

/// Says where a panic was, and not what it says: that may hold part of a request.
pub fn panicked(panic: &PanicHookInfo<'_>) {
    match panic.location() {
        Some(place) => eprintln!("jarvis-web: a request failed at {place}"),
        None => eprintln!("jarvis-web: a request failed"),
    }
}

/// Says why the program ends.
pub fn ended(error: &anyhow::Error) {
    eprintln!("jarvis-web: {error:#}");
}
