//! What goes to the log: requests that failed, by path and code. Never a text, a name or a token.

pub fn refused(method: &http::Method, path: &str, status: u16, reason: &str) {
    eprintln!("Spotify {method} {path}: {status} {reason}");
}

pub fn unanswered(method: &http::Method, path: &str, why: &str) {
    eprintln!("Spotify {method} {path}: {why}");
}

pub fn queue_unread() {
    eprintln!("Spotify's queue: not read, so only what was queued lately is known");
}
