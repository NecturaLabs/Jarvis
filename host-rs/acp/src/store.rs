//! The folder that keeps sessions for `session/load`, shared with the programs in Python
//! (`jarvis_host/acpstore.py`): its lock, when it was forgotten, and which sessions go.

use std::{
    collections::HashMap,
    fs::{self, File},
    io,
    os::unix::fs::MetadataExt as _,
    path::{Path, PathBuf},
    time::{Duration, SystemTime},
};

use jarvis_program::pyjson::dumps;
use jarvis_system::{folder, state::State};
use rustix::fs::{CWD, FlockOperation, Mode, OFlags, flock, openat};
use serde_json::{Map, Value, json};

use crate::said::WAITS;

const FORGOTTEN: &str = "forgotten";
const BEGINS: &str = "jarvis-";
const DIGITS: usize = 12;
const STALE: Duration = Duration::from_secs(WAITS.at("stale_file_s").whole() as u64);
const VERSION: u64 = 1;

/// Seconds since 1970, as Python counts them.
pub fn now() -> f64 {
    let now = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH);
    now.unwrap_or_default().as_secs_f64()
}

/// Whether Jarvis makes such an ID.
pub fn is_session(id: &str) -> bool {
    let digits = id.strip_prefix(BEGINS).unwrap_or_default();
    digits.len() == DIGITS && digits.bytes().all(is_hex)
}

fn is_hex(byte: u8) -> bool {
    matches!(byte, b'0'..=b'9' | b'a'..=b'f')
}

/// A new one.
pub fn session() -> io::Result<String> {
    let chance = getrandom::u64().map_err(io::Error::other)?;
    Ok(format!("{BEGINS}{:0DIGITS$x}", chance >> (64 - 4 * DIGITS)))
}

pub struct Store {
    pub folder: PathBuf,
    /// How many sessions it keeps, the newest.
    pub most: usize,
}

impl Store {
    pub fn conversation(&self, session: &str, mode: &str) -> PathBuf {
        let mode = if mode.is_empty() { "chat" } else { mode };
        self.folder.join(format!("{session}.{mode}.memory.json"))
    }

    /// When all sessions were last forgotten, or 0. One whose memory is older neither goes on from it
    /// nor writes it down again.
    pub fn forgotten(&self) -> f64 {
        let read = fs::read_to_string(self.folder.join(FORGOTTEN));
        read.ok()
            .and_then(|at| at.trim().parse().ok())
            .unwrap_or_default()
    }

    /// Keeps everybody out who forgets the sessions, until it is dropped.
    pub fn lock(&self) -> io::Result<File> {
        folder::make(&self.folder)?;
        let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC;
        let folder = openat(CWD, &self.folder, flags, Mode::empty())?;
        loop {
            match flock(&folder, FlockOperation::LockExclusive) {
                Err(rustix::io::Errno::INTR) => {}
                locked => return locked.map(|()| folder.into()).map_err(Into::into),
            }
        }
    }

    /// The mode and the effort a kept session was in.
    pub fn settings(&self, session: &str) -> Map<String, Value> {
        let path = self.folder.join(format!("{session}.json"));
        state(&path).read().ok().flatten().unwrap_or_default()
    }

    pub fn set_settings(&self, session: &str, mode: &str, effort: &str) -> io::Result<()> {
        let path = self.folder.join(format!("{session}.json"));
        let said = json!({"model": mode, "effort": effort, "at": now(), "version": VERSION});
        state(&path).write_text(dumps(&said).as_bytes())
    }

    /// Deletes the conversations of a session, in every mode.
    pub fn clear(&self, session: &str) -> io::Result<()> {
        self.delete(|name| {
            let rest = name.strip_prefix(session);
            rest.is_some_and(|rest| rest.starts_with('.') && rest.ends_with(".memory.json"))
        })
    }

    /// Deletes every file of a session.
    pub fn forget(&self, session: &str) -> io::Result<()> {
        self.delete(|name| {
            let rest = name.strip_prefix(session);
            rest.is_some_and(|rest| rest.starts_with('.'))
        })
    }

    fn delete(&self, is_meant: impl Fn(&str) -> bool) -> io::Result<()> {
        for (name, path) in self.files() {
            if is_meant(&name) {
                remove(&path)?;
            }
        }
        Ok(())
    }

    fn files(&self) -> impl Iterator<Item = (String, PathBuf)> {
        let files = fs::read_dir(&self.folder).into_iter().flatten().flatten();
        files.filter_map(|file| Some((file.file_name().into_string().ok()?, file.path())))
    }

    /// Deletes the oldest sessions beyond those it keeps, and what a program that was ended left of a
    /// file it wrote.
    pub fn prune(&self) -> io::Result<()> {
        // By the file with its settings, else by the newest of its files.
        let (mut newest, mut settings) = (HashMap::new(), HashMap::new());
        for (name, path) in self.files() {
            let Ok(found) = path.symlink_metadata() else {
                continue; // another program deleted it first
            };
            let written = (found.mtime(), found.mtime_nsec());
            let session = name.split('.').next().unwrap_or_default();
            if is_session(session) {
                let newest = newest.entry(session.to_owned()).or_insert(written);
                *newest = written.max(*newest);
                if name.strip_prefix(session) == Some(".json") {
                    settings.insert(session.to_owned(), written);
                }
            } else if is_left(&name) && found.is_file() && found.modified().is_ok_and(is_stale) {
                remove(&path)?;
            }
        }
        newest.extend(settings);
        let mut oldest: Vec<_> = newest.into_iter().map(|(id, at)| (at, id)).collect();
        oldest.sort();
        let more = oldest.len().saturating_sub(self.most);
        oldest[..more]
            .iter()
            .try_for_each(|(_, session)| self.forget(session))
    }
}

fn state(path: &Path) -> State<'_> {
    State {
        path,
        version: VERSION,
    }
}

fn remove(path: &Path) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        done => done,
    }
}

/// A writer gives such a file its name within moments, so an old one is nobody's.
fn is_stale(written: SystemTime) -> bool {
    written.elapsed().is_ok_and(|age| age >= STALE)
}

/// Whether a file has the name of one that is not all written: `.<file>.<letters>.tmp`, 8 of them from
/// Python and 16 from here.
fn is_left(name: &str) -> bool {
    let whole = || {
        let (file, chance) = name
            .strip_prefix('.')?
            .strip_suffix(".tmp")?
            .rsplit_once('.')?;
        let is_letter = |byte| matches!(byte, b'a'..=b'z' | b'0'..=b'9' | b'_');
        let is_made = match chance.len() {
            8 => chance.bytes().all(is_letter),
            16 => chance.bytes().all(is_hex),
            _ => false,
        };
        let of_session = file.split_once('.').is_some_and(|(id, _)| is_session(id));
        Some(is_made && (of_session || file == FORGOTTEN))
    };
    whole().unwrap_or_default()
}

#[cfg(test)]
mod tests {
    use std::collections::BTreeSet;

    use super::*;

    const ONE: &str = "jarvis-0123456789ab";

    fn write(store: &Store, name: &str, age: u64) {
        let file = File::create(store.folder.join(name)).unwrap();
        let written = SystemTime::now() - Duration::from_secs(age);
        file.set_modified(written).unwrap();
    }

    fn names(store: &Store) -> BTreeSet<String> {
        store.files().map(|(name, _)| name).collect()
    }

    fn store(most: usize) -> (tempfile::TempDir, Store) {
        let place = tempfile::tempdir().unwrap();
        let folder = place.path().into();
        (place, Store { folder, most })
    }

    #[test]
    fn a_new_id_is_one_of_jarvis_own() {
        for _ in 0..100 {
            assert!(is_session(&session().unwrap()));
        }
        for other in [
            "",
            "jarvis-",
            "jarvis-0123456789aB",
            "jarvis-0123456789abc",
            "../jarvis-0123456789ab",
        ] {
            assert!(!is_session(other), "{other}");
        }
    }

    #[test]
    fn the_oldest_sessions_go_by_when_they_were_last_used() {
        let (_place, store) = store(2);
        for (name, age) in [
            ("jarvis-000000000001.json", 10),
            ("jarvis-000000000001.chat.memory.json", 90),
            ("jarvis-000000000002.json", 40),
            // An old session, though something of it is new.
            ("jarvis-000000000002.chat.memory.json", 1),
            // Its settings were set aside, so its newest file counts.
            ("jarvis-000000000003.json.bad-1", 99),
            ("jarvis-000000000003.chat.memory.json", 20),
            ("notes.txt", 999),
        ] {
            write(&store, name, age);
        }
        store.prune().unwrap();
        let left = names(&store);
        assert!(
            left.iter()
                .all(|name| !name.starts_with("jarvis-000000000002")),
            "{left:?}"
        );
        assert_eq!(left.len(), 5);
    }

    #[test]
    fn what_a_program_that_was_ended_left_goes_once_it_is_old() {
        let (_place, store) = store(9);
        let left = [
            format!(".{ONE}.json.k3j_x9a2.tmp"),
            format!(".{ONE}.chat.memory.json.0123456789abcdef.tmp"),
            ".forgotten.k3j_x9a2.tmp".into(),
        ];
        let others = [
            ".notes.txt.k3j_x9a2.tmp".into(),
            format!(".{ONE}.json.tmp"),
            format!(".{ONE}.json.0123456789ab.tmp"),
            ".jarvis-not-a-session.json.k3j_x9a2.tmp".into(),
        ];
        let stale = STALE.as_secs() + 60;
        for name in left.iter().chain(&others) {
            write(&store, name, stale);
        }
        let new = ".jarvis-ba9876543210.json.k3j_x9a2.tmp";
        write(&store, new, stale - 120);
        // No writer makes these. They are left, and the sessions beyond the most go all the same.
        let (folder, link) = (
            ".jarvis-ba9876543210.json.a000000b.tmp",
            ".jarvis-ba9876543210.json.a111111b.tmp",
        );
        fs::create_dir(store.folder.join(folder)).unwrap();
        let old = File::open(store.folder.join(folder)).unwrap();
        old.set_modified(SystemTime::now() - Duration::from_secs(stale))
            .unwrap();
        std::os::unix::fs::symlink(store.folder.join("none"), store.folder.join(link)).unwrap();
        for number in 0..=store.most {
            write(&store, &format!("jarvis-00000000000{number}.json"), 90);
        }
        store.prune().unwrap();
        for number in 1..=store.most {
            fs::remove_file(
                store
                    .folder
                    .join(format!("jarvis-00000000000{number}.json")),
            )
            .unwrap();
        }
        let more = [new, folder, link].map(String::from);
        let kept = others.into_iter().chain(more).collect();
        assert_eq!(names(&store), kept);
    }

    #[test]
    fn a_session_is_cleared_and_forgotten_alone() {
        let (_place, store) = store(9);
        let other = "jarvis-ba9876543210.chat.memory.json";
        write(&store, other, 0);
        store.set_settings(ONE, "chat", "low").unwrap();
        write(&store, &format!("{ONE}.chat.memory.json"), 0);
        store.clear(ONE).unwrap();
        assert_eq!(store.settings(ONE)["effort"], "low");
        assert_eq!(names(&store).len(), 2);
        store.forget(ONE).unwrap();
        assert_eq!(names(&store), BTreeSet::from([other.into()]));
        assert!(store.settings(ONE).is_empty());
    }
}
