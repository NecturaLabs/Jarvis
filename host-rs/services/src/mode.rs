//! Which mode Jarvis is in, and the locks that keep a switch of modes, a restart and a request out
//! of each other's way (ADR 0017). Python's `modes.py` keeps the same file and takes the same locks.
//! `switching.rs` makes the switch.

use std::{
    fs::File,
    io::{self, Read as _},
    os::unix::fs::MetadataExt as _,
    path::Path,
    thread,
    time::{Duration, SystemTime},
};

use rustix::{
    fs::{FlockOperation, flock},
    process::geteuid,
};
use serde_json::{Map, Value};

use crate::{
    Refused,
    contract::{CONTRACT, of_updates, said},
    files::{lock_file, private_folder},
    place::Place,
    saving::wait_for,
    statefile::StateFile,
    steps::Trouble,
    strata::Mode,
};

/// The version of `mode.json` this reads.
const VERSION: u64 = 1;
/// Larger, and it is not Jarvis's file.
const LARGEST: u64 = 32 << 20;
/// How often a lock is tried that is waited for.
const AGAIN: Duration = Duration::from_millis(50);

/// The names of the modes, as they are saved and asked for.
pub const MODES: [Mode; 2] = [Mode::Normal, Mode::Coding];

impl Mode {
    pub fn named(name: &str) -> Option<Self> {
        MODES.into_iter().find(|mode| mode.name() == name)
    }

    /// What it is for, as a list of models shows it.
    pub fn purpose(self) -> &'static str {
        &CONTRACT.modes[self.name()]
    }
}

/// Who had Jarvis change its mode.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum By {
    Owner,
    Model,
    /// Coding mode went unused for long enough.
    Idle,
}

impl By {
    pub(crate) fn name(self) -> &'static str {
        match self {
            Self::Owner => "owner",
            Self::Model => "model",
            Self::Idle => "idle",
        }
    }
}

/// What `mode.json` holds.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct Saved {
    pub mode: Mode,
    pub by: By,
    /// When coding mode was last used, in seconds since 1970.
    pub used: f64,
    /// How long the model of each mode took to load the last time.
    pub load_s: Map<String, Value>,
    /// The mode a switch is being made to, from before the first file of the server changes. One that
    /// is still there afterwards was left by a switch that was killed: the files and the server may
    /// be either mode's.
    pub pending: Option<Mode>,
}

impl Saved {
    /// Reads it for one who is about to change it: a file that cannot be used is set aside.
    pub fn read(place: &Place) -> Self {
        let state = file(place).read().unwrap_or_default();
        let named = |key: &str| state.get(key).and_then(Value::as_str);
        let seconds = |value: &Value| value.as_f64().filter(|seconds| seconds.is_finite());
        let loads = state.get("load_s").and_then(Value::as_object);
        let loads = loads.into_iter().flatten().filter_map(|(name, value)| {
            let seconds = seconds(value)?;
            Some((name.clone(), seconds.into()))
        });
        Self {
            mode: named("mode").and_then(Mode::named).unwrap_or(Mode::Normal),
            by: match named("by") {
                Some("model") => By::Model,
                Some("idle") => By::Idle,
                _ => By::Owner,
            },
            used: state.get("used").and_then(seconds).unwrap_or_default(),
            load_s: loads.collect(),
            pending: named("pending").and_then(Mode::named),
        }
    }

    /// # Errors
    ///
    /// The file cannot be written.
    pub fn write(&self, place: &Place) -> io::Result<()> {
        let mut state = Map::from_iter([
            ("mode".to_owned(), self.mode.name().into()),
            ("by".to_owned(), self.by.name().into()),
            ("used".to_owned(), self.used.into()),
            ("load_s".to_owned(), self.load_s.clone().into()),
        ]);
        if let Some(pending) = self.pending {
            state.insert("pending".to_owned(), pending.name().into());
        }
        file(place).write(state)
    }
}

fn file(place: &Place) -> StateFile {
    StateFile {
        path: format!("{}/mode.json", place.state),
        version: VERSION,
    }
}

/// The mode Jarvis is in. Without a file that can be used it is the normal one. Such a file stays
/// where it is: what writes the mode next sets it aside.
pub fn current(place: &Place) -> Mode {
    let path = format!("{}/mode.json", place.state);
    match saved(&path) {
        Some(state) if state["mode"] == "coding" => Mode::Coding,
        _ => Mode::Normal,
    }
}

/// How long the model of `mode` took to load the last time, if that was ever measured.
pub fn load_seconds(place: &Place, mode: Mode) -> Option<f64> {
    let state = saved(&format!("{}/mode.json", place.state))?;
    state.get("load_s")?.get(mode.name())?.as_f64()
}

fn saved(path: &str) -> Option<Value> {
    let file = jarvis_system::file::written(Path::new(path))?;
    let found = file.metadata().ok()?;
    let own = found.uid() == geteuid().as_raw() && found.mode() & 0o077 == 0;
    if !own || found.len() > LARGEST {
        return None;
    }
    let mut text = String::new();
    file.take(LARGEST).read_to_string(&mut text).ok()?;
    let state: Value = serde_json::from_str(&text).ok()?;
    let version = state.as_object()?.get("version");
    let known = version.is_none_or(|version| version.as_u64() == Some(VERSION));
    known.then_some(state)
}

/// Seconds since 1970.
pub(crate) fn now() -> f64 {
    let since = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH);
    since.unwrap_or_default().as_secs_f64()
}

/// Whether coding mode went unused for longer than the settings leave it.
pub fn is_idle(place: &Place, values: &Map<String, Value>) -> bool {
    let after = values["coding"]["back_after_s"]
        .as_f64()
        .unwrap_or_default();
    let state = saved(&format!("{}/mode.json", place.state));
    let Some(state) = state.filter(|state| state["mode"] == "coding" && after > 0.0) else {
        return false;
    };
    let used = state.get("used").and_then(Value::as_f64);
    let used = used.filter(|used| used.is_finite()).unwrap_or_default();
    now() - used > after
}

/// Notes that coding mode is used, so that its idle time begins again. It waits for a switch, which may
/// be one that looks at that time.
///
/// # Errors
///
/// Another program keeps the lock, or a file cannot be written.
pub fn mark_used(place: &Place) -> Result<(), NotHeld> {
    let _held = lock(place)?;
    let mut state = Saved::read(place);
    if state.mode == Mode::Coding {
        state.used = now();
        state.write(place).map_err(NotHeld::File)?;
    }
    Ok(())
}

/// A lock that is held until this is dropped.
#[derive(Debug)]
pub struct Held {
    file: File,
}

impl Drop for Held {
    /// Closing the file is not enough: a program that is just being started may have it open as well.
    fn drop(&mut self) {
        let _ = flock(&self.file, FlockOperation::Unlock);
    }
}

/// Waits until nobody else changes the mode or writes the model server's files, and keeps others
/// out.
///
/// # Errors
///
/// The lock's file cannot be opened, or another program does not let go of the lock.
pub fn lock(place: &Place) -> Result<Held, NotHeld> {
    let file = opened(place, "mode.lock").map_err(NotHeld::File)?;
    match wait_for(&file, place.mode_wait) {
        Ok(()) => Ok(Held { file }),
        Err(error) if error.kind() == io::ErrorKind::TimedOut => {
            Err(NotHeld::Busy(Refused(said("mode_busy", &[]))))
        }
        Err(error) => Err(NotHeld::File(error)),
    }
}

/// As [`lock`], for as long as it takes: a switch may load a model meanwhile. `None` once `enough` says
/// that nobody wants it any more.
///
/// # Errors
///
/// The lock's file cannot be opened.
pub(crate) fn lock_unless(place: &Place, enough: &dyn Fn() -> bool) -> io::Result<Option<Held>> {
    loop {
        if enough() {
            return Ok(None);
        }
        if let Some(held) = only_one(place, "mode.lock")? {
            return Ok(Some(held));
        }
        thread::sleep(AGAIN);
    }
}

/// Keeps the requests to the voice service out, from their first word to the last of the answer. `None`
/// when there is one.
///
/// # Errors
///
/// The lock's file cannot be opened.
pub fn no_voice(place: &Place) -> io::Result<Option<Held>> {
    only_one(place, "voice-request.lock")
}

/// Why a lock is not held.
#[derive(Debug)]
pub enum NotHeld {
    /// Another program holds it, and does not let go.
    Busy(Refused),
    File(io::Error),
}

impl From<NotHeld> for Trouble {
    fn from(why: NotHeld) -> Self {
        match why {
            NotHeld::Busy(why) => why.into(),
            NotHeld::File(why) => why.into(),
        }
    }
}

/// Keeps requests from beginning, for a restart of the model server would cut one off. `None` when
/// one is being answered already.
///
/// # Errors
///
/// The lock's file cannot be opened.
pub fn nobody_answering(place: &Place) -> io::Result<Option<Held>> {
    only_one(place, "mode-answering.lock")
}

/// Marks that a request is answered, so that no switch of modes cuts it off. One that begins during a
/// switch waits for that. `None` once `enough` says that nobody waits for the answer any more.
///
/// # Errors
///
/// The lock's file cannot be opened.
pub fn answering(place: &Place, enough: &dyn Fn() -> bool) -> io::Result<Option<Held>> {
    let file = opened(place, "mode-answering.lock")?;
    loop {
        match flock(&file, FlockOperation::NonBlockingLockShared) {
            Ok(()) => return Ok(Some(Held { file })),
            Err(rustix::io::Errno::WOULDBLOCK) if enough() => return Ok(None),
            Err(rustix::io::Errno::WOULDBLOCK) => thread::sleep(AGAIN),
            Err(error) => return Err(error.into()),
        }
    }
}

/// Takes a lock, or `None` when another program holds it.
fn only_one(place: &Place, name: &str) -> io::Result<Option<Held>> {
    let file = opened(place, name)?;
    match flock(&file, FlockOperation::NonBlockingLockExclusive) {
        Ok(()) => Ok(Some(Held { file })),
        Err(rustix::io::Errno::WOULDBLOCK) => Ok(None),
        Err(error) => Err(error.into()),
    }
}

/// Keeps every request out while Jarvis is updated: no switch of modes, no chat and no voice.
///
/// # Errors
///
/// A request is answered or a mode is switched, or a lock's file cannot be opened.
pub fn quiet(place: &Place) -> Result<[Held; 3], Trouble> {
    let mode = lock(place)?;
    let chat = nobody_answering(place)?;
    let voice = no_voice(place)?;
    match (chat, voice) {
        (Some(chat), Some(voice)) => Ok([mode, chat, voice]),
        _ => Err(Trouble::Busy(of_updates("answering", &[]))),
    }
}

fn opened(place: &Place, name: &str) -> io::Result<File> {
    private_folder(Path::new(&place.state))?;
    lock_file(&format!("{}/{name}", place.state))
}

#[cfg(test)]
mod tests {
    use std::{
        fs::{self, Permissions},
        os::unix::fs::{PermissionsExt as _, symlink},
    };

    use jarvis_settings::folders::Folders;

    use super::*;

    fn place(home: &Path) -> Place {
        let folders = Folders {
            home: home.into(),
            config: home.join("config"),
            state: home.join("state"),
            data: home.join("data"),
        };
        Place::new(&folders, false, Path::new("/j/bin/python")).unwrap()
    }

    #[test]
    fn only_a_private_file_of_a_known_version_says_the_mode() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        assert_eq!(current(&place), Mode::Normal);

        fs::create_dir_all(&place.state).unwrap();
        let path = format!("{}/mode.json", place.state);
        let says = |text: &str, mode: u32| {
            fs::write(&path, text).unwrap();
            fs::set_permissions(&path, Permissions::from_mode(mode)).unwrap();
            current(&place)
        };
        let coding = r#"{"version": 1, "mode": "coding"}"#;
        assert_eq!(says(coding, 0o600), Mode::Coding);
        assert_eq!(says(r#"{"mode": "coding"}"#, 0o600), Mode::Coding);
        for text in [
            r#"{"version": 2, "mode": "coding"}"#,
            "[]",
            "{",
            r#"{"mode": 1}"#,
        ] {
            assert_eq!(says(text, 0o600), Mode::Normal, "{text}");
        }
        assert_eq!(says(coding, 0o644), Mode::Normal);

        says(coding, 0o600);
        fs::rename(&path, home.path().join("elsewhere")).unwrap();
        symlink(home.path().join("elsewhere"), &path).unwrap();
        assert_eq!(current(&place), Mode::Normal);
    }

    #[test]
    fn a_request_and_a_restart_keep_each_other_out() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let restart = nobody_answering(&place).unwrap();
        assert!(restart.is_some());
        assert!(nobody_answering(&place).unwrap().is_none());
        drop(restart);

        let request = opened(&place, "mode-answering.lock").unwrap();
        flock(&request, FlockOperation::LockShared).unwrap();
        assert!(nobody_answering(&place).unwrap().is_none());
        drop(request);
        assert!(nobody_answering(&place).unwrap().is_some());
        // A program that is just being started has every open file for a moment.
        let mark = answering(&place, &|| true).unwrap().unwrap();
        let inherited = mark.file.try_clone().unwrap();
        drop(mark);
        assert!(nobody_answering(&place).unwrap().is_some());
        drop(inherited);
    }
}
