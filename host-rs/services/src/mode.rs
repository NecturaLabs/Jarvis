//! Which mode Jarvis is in, and the locks that keep a switch of modes, a restart and a request out
//! of each other's way (ADR 0017). Python's `modes.py` takes the same locks and makes the switch.

use std::{
    fs::File,
    io::{self, Read as _},
    os::unix::fs::MetadataExt as _,
    path::Path,
};

use rustix::{
    fs::{FlockOperation, flock},
    process::geteuid,
};
use serde_json::Value;

use crate::{
    Refused,
    contract::{of_updates, said},
    files::{lock_file, private_folder},
    place::Place,
    saving::wait_for,
    steps::Trouble,
    strata::Mode,
};

/// The version of `mode.json` this reads.
const VERSION: u64 = 1;
/// Larger, and it is not Jarvis's file.
const LARGEST: u64 = 32 << 20;
/// How often a lock is tried that is waited for.
const AGAIN: std::time::Duration = std::time::Duration::from_millis(50);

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
    let name = match mode {
        Mode::Normal => "normal",
        Mode::Coding => "coding",
    };
    state.get("load_s")?.get(name)?.as_f64()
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

/// A lock that is held until this is dropped.
#[derive(Debug)]
pub struct Held {
    _file: File,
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
        Ok(()) => Ok(Held { _file: file }),
        Err(error) if error.kind() == io::ErrorKind::TimedOut => {
            Err(NotHeld::Busy(Refused(said("mode_busy", &[]))))
        }
        Err(error) => Err(NotHeld::File(error)),
    }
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
            Ok(()) => return Ok(Some(Held { _file: file })),
            Err(rustix::io::Errno::WOULDBLOCK) if enough() => return Ok(None),
            Err(rustix::io::Errno::WOULDBLOCK) => std::thread::sleep(AGAIN),
            Err(error) => return Err(error.into()),
        }
    }
}

/// Takes a lock, or `None` when another program holds it.
fn only_one(place: &Place, name: &str) -> io::Result<Option<Held>> {
    let file = opened(place, name)?;
    match flock(&file, FlockOperation::NonBlockingLockExclusive) {
        Ok(()) => Ok(Some(Held { _file: file })),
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
    let voice = only_one(place, "voice-request.lock")?;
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
    }
}
