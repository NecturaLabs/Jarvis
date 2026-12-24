//! How many actions run in a while (`[boundaries] max_actions`), counted in a file that the profile's
//! other programs share: `jarvis/ratelimit.py` in Rust.

use std::{
    fs::File,
    io::{self, Read as _, Seek as _, Write as _},
    sync::{Mutex, PoisonError},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use jarvis_gate::Refusal;
use jarvis_program::{
    log::{Event, Level},
    pyjson::dumps,
};
use jarvis_system::{alone::hold, inside::Inside};
use rustix::fs::{Mode, OFlags, fchmod};
use serde_json::{Map, Number, Value, json};

const NAME: &str = "actions.json";
/// How long one waits for another program that has the file.
const WAIT: Duration = Duration::from_secs(2);
/// No count is that long.
const MOST_BYTES: u64 = 1 << 20;

pub struct Actions {
    limit: u64,
    window_s: Number,
    /// Those of this request, in seconds of the clock. They count too: the file may have been emptied.
    own: Mutex<Vec<f64>>,
}

fn now() -> f64 {
    let now = SystemTime::now().duration_since(UNIX_EPOCH);
    now.unwrap_or_default().as_secs_f64()
}

impl Actions {
    /// By the settings of the profile, `[boundaries]`.
    pub fn of(boundaries: &Value) -> Self {
        Self {
            // Without a number nothing runs.
            limit: boundaries["max_actions"].as_u64().unwrap_or(0),
            window_s: boundaries["actions_window_s"]
                .as_number()
                .cloned()
                .unwrap_or_else(|| 0.into()),
            own: Mutex::default(),
        }
    }

    fn has_room(&self, taken: &[f64]) -> bool {
        (taken.len() as u64) < self.limit
    }

    /// Those still in the window. A time later than now is taken as now.
    fn recent(&self, taken: &[f64], now: f64) -> Vec<f64> {
        let window = self.window_s.as_f64().unwrap_or_default();
        let taken = taken.iter().map(|time| time.min(now));
        taken.filter(|time| now - time < window).collect()
    }

    /// Counts one more action, if there is room for it. It waits for the file, which is in `state`.
    pub fn take(&self, state: &Inside) -> bool {
        let mut own = self.own.lock().unwrap_or_else(PoisonError::into_inner);
        *own = self.recent(&own, now());
        if !self.has_room(&own) {
            return false;
        }
        let shared = self.shared(state).unwrap_or_else(|error| {
            let words = "The count of actions could not be used";
            Event::new(Level::Warning, "web.actions.uncounted", words)
                .error(format_args!("{:?}", error.kind()))
                .write();
            Some(now())
        });
        own.extend(shared);
        shared.is_some()
    }

    /// Whether there is no room for one more. It counts nothing.
    pub fn is_full(&self, state: &Inside) -> bool {
        let mut own = self.own.lock().unwrap_or_else(PoisonError::into_inner);
        *own = self.recent(&own, now());
        if !self.has_room(&own) {
            return true;
        }
        let taken = state.file(NAME, OFlags::RDONLY).and_then(|mut file| {
            if !hold(&file, WAIT) {
                return Err(io::ErrorKind::TimedOut.into());
            }
            read(&mut file)
        });
        // Without the file the own ones are all that counts, as with `take`.
        let taken = taken.ok().flatten().unwrap_or_default();
        !self.has_room(&self.recent(&taken, now()))
    }

    /// Takes a place in the file, and says when. None: it has no room.
    fn shared(&self, state: &Inside) -> io::Result<Option<f64>> {
        let private = Mode::RUSR | Mode::WUSR;
        let mut file = state.file_with(NAME, OFlags::RDWR | OFlags::CREATE, private)?;
        if !hold(&file, WAIT) {
            return Err(io::ErrorKind::TimedOut.into());
        }
        if !file.metadata()?.is_file() {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        fchmod(&file, private)?;
        let now = now(); // After the wait: it would otherwise date the place too early.
        let read = read(&mut file)?;
        let mut taken = self.recent(read.as_deref().unwrap_or_default(), now);
        let has_room = self.has_room(&taken);
        if has_room {
            taken.push(now);
        }
        if read.as_ref() != Some(&taken) {
            // Over the old count and then cut: never an empty file, which would be no actions.
            let text = dumps(&json!({"taken": taken}));
            file.rewind()?;
            file.write_all(text.as_bytes())?;
            file.set_len(text.len() as u64)?;
        }
        Ok(has_room.then_some(now))
    }

    /// The limit and its window, as the audit log has them.
    pub fn limits(&self) -> Map<String, Value> {
        let limits = [
            ("limit".to_owned(), self.limit.into()),
            ("window_s".to_owned(), self.window_s.clone().into()),
        ];
        limits.into_iter().collect()
    }

    /// What is said of an action that had no place.
    pub fn refusal(&self) -> Refusal {
        jarvis_gate::limited(self.limit, &self.window_s)
    }
}

/// The times in the file. None: it is damaged, and the count starts again.
fn read(file: &mut File) -> io::Result<Option<Vec<f64>>> {
    let mut text = Vec::new();
    file.take(MOST_BYTES + 1).read_to_end(&mut text)?;
    if text.is_empty() {
        return Ok(Some(Vec::new()));
    }
    let kept = Some(text).filter(|text| text.len() as u64 <= MOST_BYTES);
    let kept = kept.and_then(|text| serde_json::from_slice::<Value>(&text).ok());
    let taken = kept.and_then(|kept| {
        let taken = kept.get("taken")?.as_array()?;
        Some(taken.iter().filter_map(Value::as_f64).collect())
    });
    if taken.is_none() {
        let words = "The count of actions was damaged and starts again";
        Event::new(Level::Warning, "web.actions.damaged", words).write();
    }
    Ok(taken)
}

#[cfg(test)]
mod tests {
    use std::fs;

    use jarvis_system::folder::Private;

    use super::*;

    fn actions(limit: u64) -> Actions {
        Actions::of(&json!({"max_actions": limit, "actions_window_s": 600.0}))
    }

    fn place() -> (Private, Inside) {
        let folder = Private::new(&std::env::temp_dir(), "jarvis-web-").unwrap();
        let inside = Inside::root(folder.path()).unwrap();
        (folder, inside)
    }

    #[test]
    fn all_requests_of_a_profile_share_the_places() {
        let (folder, state) = place();
        assert!(actions(2).take(&state));
        assert!(actions(2).take(&state));
        assert!(!actions(2).take(&state));
        let kept: Value =
            serde_json::from_slice(&fs::read(folder.path().join(NAME)).unwrap()).unwrap();
        assert_eq!(kept["taken"].as_array().unwrap().len(), 2);
        assert!(actions(3).take(&state));
    }

    #[test]
    fn an_action_counts_for_as_long_as_the_window() {
        let (folder, state) = place();
        let file = folder.path().join(NAME);
        let (old, new) = (now() - 601.0, now() - 590.0);
        fs::write(&file, json!({"taken": [old, new]}).to_string()).unwrap();
        assert!(!actions(1).take(&state));
        assert!(actions(2).take(&state));
        // A clock that was set back makes no action count longer than from now.
        fs::write(&file, json!({"taken": [now() + 9e9]}).to_string()).unwrap();
        assert!(!actions(1).take(&state));
        let kept: Value = serde_json::from_slice(&fs::read(&file).unwrap()).unwrap();
        assert!(kept["taken"][0].as_f64().unwrap() <= now());
    }

    #[test]
    fn a_file_that_was_emptied_or_damaged_gives_a_request_no_second_window() {
        for damage in ["", "{", "[1]", r#"{"taken": 3}"#] {
            let (folder, state) = place();
            let own = actions(1);
            assert!(own.take(&state));
            fs::write(folder.path().join(NAME), damage).unwrap();
            assert!(!own.take(&state), "{damage}");
            assert!(actions(1).take(&state), "{damage}");
        }
    }

    #[test]
    fn a_link_or_another_programs_lock_leaves_the_requests_own_count() {
        let (folder, state) = place();
        let away = folder.path().join("away");
        fs::write(&away, "mine").unwrap();
        std::os::unix::fs::symlink(&away, folder.path().join(NAME)).unwrap();
        let own = actions(1);
        assert_eq!([own.take(&state), own.take(&state)], [true, false]);
        assert_eq!(fs::read(&away).unwrap(), b"mine");

        let (folder, state) = place();
        let held = File::create(folder.path().join(NAME)).unwrap();
        assert!(hold(&held, Duration::ZERO));
        let own = actions(1);
        assert_eq!([own.take(&state), own.take(&state)], [true, false]);
    }

    #[test]
    fn no_place_is_said_in_the_gates_words() {
        assert!(!Actions::of(&json!({})).take(&place().1));
        let said = actions(3).refusal().text;
        assert!(said.contains("3 actions in 10 minutes"), "{said}");
    }
}
