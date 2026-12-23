//! What requests heard in PC audio opened, which is all that such a request may change or stop
//! (`pc/spawned.py`). It is known for as long as this program runs.
//!
//! Hyprland gives the address of a window to a later one, and Linux the number of a process. So a window
//! is known by all that tells it apart, and a process by its number and when it started.

use std::{
    collections::HashMap,
    sync::{LazyLock, Mutex, MutexGuard, PoisonError},
};

use serde_json::Value;

#[derive(Default)]
struct Opened {
    /// As the toolbox tells a window apart, with its process last.
    windows: Vec<Value>,
    processes: HashMap<u64, u64>,
}

static OPENED: LazyLock<Mutex<Opened>> = LazyLock::new(Mutex::default);

fn opened() -> MutexGuard<'static, Opened> {
    OPENED.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The process of a window.
pub fn process_of(window: &Value) -> Option<u64> {
    window[3].as_u64().filter(|pid| *pid > 1)
}

/// Keeps a window that such a request opened. `started` is when its process did: one from before
/// `since` was the user's already, and stays theirs.
pub fn add(window: Value, started: Option<u64>, since: u64) {
    let mut opened = opened();
    if let (Some(pid), Some(started)) = (process_of(&window), started.filter(|it| *it >= since)) {
        opened.processes.insert(pid, started);
    }
    let has_address = window[0]
        .as_str()
        .is_some_and(|address| !address.is_empty());
    if has_address && !opened.windows.contains(&window) {
        opened.windows.push(window);
    }
}

/// Every such window.
pub fn windows() -> Vec<Value> {
    opened().windows.clone()
}

/// Forgets those that are closed: `open` is every window there is.
pub fn keep_only(open: &[Value]) {
    opened().windows.retain(|window| open.contains(window));
}

/// Whether such a request opened the process with this number that started then.
pub fn has_process(pid: u64, started: u64) -> bool {
    opened().processes.get(&pid) == Some(&started)
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::{add, has_process, windows};

    #[test]
    fn a_process_from_before_is_not_what_was_opened() {
        let window = |address: &str, pid: u64| json!([address, "1a", "kitty", pid]);
        add(window("0x1", 4_000_001), Some(50), 50);
        add(window("0x2", 4_000_002), Some(49), 50);
        add(window("0x3", 4_000_003), None, 50);
        add(window("", 4_000_004), Some(60), 50);
        let known = windows();
        for (address, is_known) in [("0x1", true), ("0x2", true), ("0x3", true), ("", false)] {
            let of = known.iter().any(|window| window[0] == address);
            assert_eq!(of, is_known, "{address}");
        }
        assert!(has_process(4_000_001, 50) && has_process(4_000_004, 60));
        // The number alone may be another's by now.
        assert!(!has_process(4_000_001, 51));
        assert!(!has_process(4_000_002, 49) && !has_process(4_000_003, 50));
    }
}
