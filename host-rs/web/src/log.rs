//! What this program says to the log: nothing a client sent, all in one place.

/// Says that a request ended without an answer after it had changed something.
pub fn unfinished(path: &str, error: &anyhow::Error) {
    eprintln!("jarvis-web: {path} was not finished: {error:#}");
}

/// Says why the program ends.
pub fn ended(error: &anyhow::Error) {
    eprintln!("jarvis-web: {error:#}");
}
