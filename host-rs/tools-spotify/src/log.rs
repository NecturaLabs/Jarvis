//! What goes to the log: requests that failed, by route and code. Never a text, a name or a token.

use crate::net::Lost;
use jarvis_program::log::{Event, Level, Outcome};

tokio::task_local! {
    static REQUEST: String;
}

/// Does `work` for the request that the log calls `request`.
pub async fn within<T>(request: &str, work: impl Future<Output = T>) -> T {
    REQUEST.scope(request.to_owned(), work).await
}

fn line(name: &'static str, message: &'static str) -> Event {
    let event = Event::new(Level::Warning, name, message);
    match REQUEST.try_with(Clone::clone) {
        Ok(request) => event.request(&request),
        Err(_) => event,
    }
}

fn failed(method: &http::Method, path: &str) -> Event {
    line("spotify.request.failed", "Spotify did not do a request")
        .code("method", method)
        .code("route", route(path))
}

/// `path` without the ID of a playlist, which says what somebody listens to.
fn route(path: &str) -> String {
    let mut parts: Vec<&str> = path.split('/').collect();
    if let ["", "playlists", id, ..] = parts.as_mut_slice() {
        *id = "*";
    }
    parts.join("/")
}

pub fn refused(method: &http::Method, path: &str, status: u16, reason: &str) {
    let mut line = failed(method, path)
        .outcome(Outcome::Refused)
        .count("status", status.into());
    if !reason.is_empty() {
        line = line.code("reason", reason);
    }
    line.write();
}

pub fn unanswered(method: &http::Method, path: &str, why: Lost) {
    let (outcome, error) = match why {
        Lost::Unreachable => (Outcome::Failed, "unreachable"),
        Lost::Slow => (Outcome::Timeout, "slow"),
        Lost::Broken => (Outcome::Failed, "broken"),
    };
    failed(method, path).outcome(outcome).error(error).write();
}

/// Only what was queued lately is known then.
pub fn queue_unread() {
    line("spotify.queue.unread", "Spotify's queue was not read").write();
}

#[cfg(test)]
mod tests {
    use super::route;

    #[test]
    fn a_route_names_no_playlist() {
        assert_eq!(route("/playlists/37i9dQ/items"), "/playlists/*/items");
        assert_eq!(route("/playlists/37i9dQ"), "/playlists/*");
        assert_eq!(route("/me/player/play"), "/me/player/play");
    }
}
