//! What Jarvis does with the user's running programs. For now it only lists them.
//!
//! A process is chosen by its number and never by a name or a pattern. Python keeps which numbers a
//! request was shown, and asks whose request it is.

mod facts;
mod find;
mod names;
mod programs;
mod protected;
mod table;
mod windows;

use std::path::PathBuf;

use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json};

/// What the caller knows of this PC. Each call says it, so none here can be old.
#[derive(Deserialize)]
struct Place {
    /// Where Linux lists the processes: `/proc`.
    processes: PathBuf,
    /// The user whose programs these are.
    user: u32,
    /// The caller's own process. This program's own is known here.
    own: u32,
    /// Seconds since 1970.
    now: f64,
    /// Ticks in a second of processor time, and bytes in a page of memory.
    ticks: f64,
    page: u64,
    processors: f64,
    /// Hyprland's socket, or nothing outside of it.
    socket: Option<PathBuf>,
}

impl Place {
    fn own(&self) -> [u32; 2] {
        [self.own, std::process::id()]
    }
}

pub fn knows(name: &str) -> bool {
    name == "find_processes"
}

/// Does one call, and nothing when Python must. It waits for the disk, Hyprland and, for a listing of
/// every program, half a second.
pub fn call(name: &str, args: Value, setting: Value) -> Option<Value> {
    let place: Place = read(setting)?;
    if !knows(name) {
        return None;
    }
    if args.get("name").is_none() {
        return Some(json!({"done": programs::list(&read(args)?, &place)}));
    }
    Some(match find::find(&read(args)?, &place) {
        Ok(found) => json!({"done": found}),
        Err(why) => json!({"failed": {"kind": "operation", "text": why}}),
    })
}

fn read<T: DeserializeOwned>(value: Value) -> Option<T> {
    serde_json::from_value(value).ok()
}

/// How long ago a process started. Nothing when Linux does not say when the PC did.
fn age(started: u64, place: &Place) -> Option<String> {
    const UNITS: [(i64, &str, &str); 3] = [
        (86_400, "day", "days"),
        (3_600, "hour", "hours"),
        (60, "minute", "minutes"),
    ];
    let stat = std::fs::read_to_string(place.processes.join("stat")).ok()?;
    let mut booted = 0.0;
    for time in stat.lines().filter_map(|line| line.strip_prefix("btime ")) {
        booted = time.trim().parse().ok()?;
    }
    // Whole seconds: what is left of one does not count.
    let seconds = (place.now - (booted + started as f64 / place.ticks)) as i64;
    let unit = UNITS.iter().find(|(size, _, _)| seconds >= *size);
    Some(unit.map_or_else(
        || facts::say("age", "now", &[]),
        |(size, one, many)| {
            let count = seconds / size;
            let unit = if count == 1 { one } else { many };
            facts::say("age", unit, &[("count", &count.to_string())])
        },
    ))
}
