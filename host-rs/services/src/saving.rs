//! Saves settings to `config.toml`, under the lock that Python's `config.save` takes.

use std::{
    fs, io,
    path::Path,
    thread,
    time::{Duration, Instant},
};

use jarvis_settings::{newest, parse, write::Change};
use rustix::fs::{FlockOperation, flock};

use crate::{Refused, files, place::Place};

/// How long to wait for another program that saves.
const LONGEST: Duration = Duration::from_secs(5);

/// Why settings were not saved.
#[derive(Debug)]
pub enum NotSaved {
    /// The file, or what it would become, is not valid.
    Refused(Refused),
    File(io::Error),
}

impl Place {
    /// Makes these settings say something else. What another program saved in between stays, and so
    /// does every line of the user's that is about something else. The file as it was before a new
    /// schema version is kept beside it.
    ///
    /// # Errors
    ///
    /// The settings would not be valid, another program holds the file, or it cannot be written.
    pub fn save(&self, changes: &[Change<'_>]) -> Result<(), NotSaved> {
        let path = self.settings_file();
        files::private_folder(Path::new(&self.config)).map_err(NotSaved::File)?;
        let lock = files::lock_file(&format!("{}/.config.toml.lock", self.config));
        let lock = lock.map_err(NotSaved::File)?;
        wait_for(&lock, LONGEST).map_err(NotSaved::File)?;
        let text = self.settings_text().map_err(NotSaved::File)?;
        if let Ok(old) = parse(&text, &self.folders)
            && old.migration.found < newest()
        {
            let beside = format!("{path}.v{}.bak", old.migration.found);
            if !Path::new(&beside).exists() {
                files::write(&beside, text.as_bytes(), files::PRIVATE).map_err(NotSaved::File)?;
            }
        }
        let new = jarvis_settings::write::changed(&text, changes, &self.folders);
        let new = new.map_err(|refused| NotSaved::Refused(Refused(refused.said)))?;
        files::write(&path, new.as_bytes(), files::PRIVATE).map_err(NotSaved::File)
    }

    /// The settings file as it is, or nothing when there is none.
    pub(crate) fn settings_text(&self) -> io::Result<String> {
        match fs::read_to_string(self.settings_file()) {
            Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(String::new()),
            read => read,
        }
    }
}

/// Takes a lock, unless another program holds it for longer than `most`.
fn wait_for(file: &fs::File, most: Duration) -> io::Result<()> {
    let until = Instant::now() + most;
    loop {
        match flock(file, FlockOperation::NonBlockingLockExclusive) {
            Err(rustix::io::Errno::WOULDBLOCK) if Instant::now() < until => {
                thread::sleep(Duration::from_millis(20));
            }
            Err(rustix::io::Errno::WOULDBLOCK) => return Err(io::ErrorKind::TimedOut.into()),
            taken => return Ok(taken?),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_save_does_not_wait_for_ever() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("lock");
        let path = path.to_str().unwrap();
        let (one, two) = (
            files::lock_file(path).unwrap(),
            files::lock_file(path).unwrap(),
        );
        wait_for(&one, Duration::ZERO).unwrap();
        let waited = wait_for(&two, Duration::from_millis(50)).unwrap_err();
        assert_eq!(waited.kind(), io::ErrorKind::TimedOut);
        drop(one);
        wait_for(&two, Duration::ZERO).unwrap();
    }
}
