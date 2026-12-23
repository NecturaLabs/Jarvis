//! Stops that came before their request, over a slow line. They are kept as files beside the runs, so
//! that a restart between the two loses none: `webchat/run_meta.py` reads and writes the same.

use std::{
    io,
    path::{Path, PathBuf},
    time::{Duration, SystemTime},
};

use jarvis_contracts::{Json, LIMITS};

use super::files;

const STOPS: Json = LIMITS.at("early_stop");
const KEPT: Duration = Duration::from_secs(STOPS.at("seconds").whole() as u64);
const MOST: usize = STOPS.at("account").whole();

fn file(folder: &Path, request: &str) -> PathBuf {
    folder.join(request).with_extension("stop")
}

/// How long ago a stop came. One from the future came just now.
fn age(file: &Path) -> Option<Duration> {
    let info = file.symlink_metadata().ok()?;
    let at = info.modified().ok().filter(|_| info.is_file())?;
    Some(SystemTime::now().duration_since(at).unwrap_or_default())
}

/// Keeps a stop for the request, which did not come yet. `folder` is of the account's runs.
pub fn keep(folder: &Path, request: &str) -> io::Result<()> {
    let mut kept: Vec<(Duration, PathBuf)> = Vec::new();
    for entry in std::fs::read_dir(folder).into_iter().flatten().flatten() {
        let file = entry.path();
        if file.extension().is_some_and(|kind| kind == "stop") {
            kept.push((age(&file).unwrap_or(Duration::MAX), file));
        }
    }
    kept.sort();
    let room = MOST - 1;
    for (at, (age, file)) in kept.iter().enumerate() {
        if at >= room || *age >= KEPT {
            files::remove(file)?;
        }
    }
    files::write(&file(folder, request), b"")
}

/// Whether the request was stopped before it came. That stop is used up.
pub fn take(folder: &Path, request: &str) -> bool {
    let file = file(folder, request);
    let is_fresh = age(&file).is_some_and(|age| age < KEPT);
    is_fresh && files::remove(&file).is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_stop_waits_a_minute_for_its_request_and_is_used_once() {
        let root = files::Scratch::new();
        let folder = root.0.join("runs").join("p");
        assert!(!take(&folder, "a"));
        keep(&folder, "a").unwrap();
        assert!(!take(&folder, "b"));
        assert!(take(&folder, "a"));
        assert!(!take(&folder, "a"));
        keep(&folder, "a").unwrap();
        let old = std::fs::File::open(file(&folder, "a")).unwrap();
        old.set_modified(SystemTime::now() - KEPT).unwrap();
        assert!(!take(&folder, "a"));
        for number in 0..MOST + 5 {
            keep(&folder, &format!("{number}")).unwrap();
        }
        assert_eq!(std::fs::read_dir(&folder).unwrap().count(), MOST);
        assert!(take(&folder, &format!("{}", MOST + 4)));
    }
}
