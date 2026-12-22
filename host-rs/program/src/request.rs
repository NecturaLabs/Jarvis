//! Which request the log names, for work that does not carry it along.

use jarvis_log::{Event, Level};

tokio::task_local! {
    static REQUEST: String;
}

/// Does `work` for the request that the log calls `request`.
pub async fn within<T>(request: &str, work: impl Future<Output = T>) -> T {
    REQUEST.scope(request.to_owned(), work).await
}

/// Begins a line of the log about the request at hand, if there is one.
pub fn event(level: Level, name: &'static str, message: &'static str) -> Event {
    let event = Event::new(level, name, message);
    match REQUEST.try_with(Clone::clone) {
        Ok(request) => event.request(&request),
        Err(_) => event,
    }
}
