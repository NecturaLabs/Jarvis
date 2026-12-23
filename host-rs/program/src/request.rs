//! Which request the log names, for work that does not carry it along.

use jarvis_log::{Event, Level};

tokio::task_local! {
    static REQUEST: String;
}

/// Does `work` for the request that the log calls `request`.
pub async fn within<T>(request: &str, work: impl Future<Output = T>) -> T {
    REQUEST.scope(request.to_owned(), work).await
}

/// Does `work`, which waits for the disk, for the request that the log calls `request`.
pub fn within_here<T>(request: &str, work: impl FnOnce() -> T) -> T {
    REQUEST.sync_scope(request.to_owned(), work)
}

/// `work` for another task, which the log calls as it calls the one at hand.
pub fn carrying<T>(work: impl Future<Output = T>) -> impl Future<Output = T> {
    let request = REQUEST.try_with(Clone::clone).unwrap_or_default();
    REQUEST.scope(request, work)
}

/// Begins a line of the log about the request at hand, if there is one.
pub fn event(level: Level, name: &'static str, message: &'static str) -> Event {
    let event = Event::new(level, name, message);
    match REQUEST.try_with(Clone::clone) {
        Ok(request) => event.request(&request),
        Err(_) => event,
    }
}
