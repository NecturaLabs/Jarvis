//! What Jarvis does with the user's running programs and with the PC as a whole: it lists the programs and
//! stops one, says how busy the PC is, and looks at what the user has it watch.
//!
//! A process is chosen by its number and never by a name or a pattern. Python keeps which numbers a
//! request was shown, and asks whose request it is.

pub mod bounded;
mod disks;
mod facts;
mod find;
mod names;
mod programs;
mod protected;
mod report;
pub mod sensors;
mod stats;
mod stop;
mod table;
mod watch;
mod windows;

use std::{
    path::{Path, PathBuf},
    sync::Arc,
    thread::sleep,
    time::Duration,
};

pub use disks::Space;
pub use jarvis_disks as drives;
use jarvis_disks::{Drive, Unknown};
use jarvis_system::scope::Stop;
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};

/// What the caller knows of this PC. Each call says it, so none here can be old.
#[derive(Clone, Deserialize)]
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
    /// Folders of desktop entries, the user's own first. Without them any fullscreen window may be a
    /// game's.
    #[serde(default)]
    entries: Vec<PathBuf>,
}

impl Place {
    fn own(&self) -> [u32; 2] {
        [self.own, std::process::id()]
    }
}

/// What is not in a file. A test answers for the PC.
pub trait Pc: Send + Sync {
    /// Waits while something is measured.
    fn pause(&self, time: Duration);
    /// How large the file system is that a folder is on, and how much of it is used.
    fn space(&self, folder: &Path) -> Option<Space>;
    /// What the drives say of their health, in this time at most.
    fn drives(&self, time: Duration) -> Result<Vec<Drive>, Unknown>;
}

/// The computer itself.
pub struct Computer;

impl Pc for Computer {
    fn pause(&self, time: Duration) {
        sleep(time);
    }

    fn space(&self, folder: &Path) -> Option<Space> {
        let found = rustix::fs::statvfs(folder).ok()?;
        Some(Space {
            total: found.f_blocks * found.f_frsize,
            used: found.f_blocks.saturating_sub(found.f_bfree) * found.f_frsize,
        })
    }

    fn drives(&self, time: Duration) -> Result<Vec<Drive>, Unknown> {
        drives::read(time)
    }
}

const TOOLS: [&str; 6] = [
    "find_processes",
    "check_process",
    "stop_process",
    "pc_stats",
    "watch_target",
    "watch_look",
];

pub fn knows(name: &str) -> bool {
    TOOLS.contains(&name)
}

/// Does one call, and nothing when Python must. It waits for the disk, Hyprland, half a second for a
/// listing of every program, and some seconds for one that was told to stop. For the figures of `pc_stats` and
/// for a look of a watch it waits only as long as `contracts/processes.json` says, whatever hangs.
pub fn call(
    name: &str,
    args: Value,
    setting: Value,
    pc: &Arc<dyn Pc>,
    stop: &Stop,
) -> Option<Value> {
    let place: Place = read(setting.clone())?;
    match name {
        "find_processes" if args.get("name").is_none() => {
            answer(Ok::<_, ()>(programs::list(&read(args)?, &place, &**pc)))
        }
        "find_processes" => answer(
            find::find(&read(args)?, &place)
                .map_err(|why| json!({"kind": "operation", "text": why})),
        ),
        "check_process" => answer(stop::check(&read(args)?, &place)),
        "stop_process" => answer(stop::stop(&read(args)?, &place)),
        "pc_stats" => {
            let (asked, setting) = (read(args)?, read(setting)?);
            answer(Ok::<_, ()>(stats::stats(&asked, &place, &setting, pc)))
        }
        "watch_target" => answer(
            watch::target(&read(args)?, &place)
                .map_err(|why| json!({"kind": "operation", "text": why})),
        ),
        "watch_look" => {
            let (asked, setting) = (read(args)?, read(setting)?);
            answer(Ok::<_, ()>(watch::look(asked, &setting, &place, stop)))
        }
        _ => None,
    }
}

/// What was done, or why it was not, in words for the model.
fn answer(done: Result<impl Serialize, impl Serialize>) -> Option<Value> {
    Some(match done {
        Ok(done) => json!({"done": done}),
        Err(failed) => json!({"failed": failed}),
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
