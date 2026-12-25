//! What a profile's Jarvis is told and may do, remembered until something of it changes: asking for it
//! takes the start of a program.

use std::{
    collections::{BTreeMap, VecDeque},
    ffi::OsStr,
    io,
    os::unix::ffi::OsStrExt as _,
    path::Path,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
};

use anyhow::Context as _;
use jarvis_system::names::text;
use jiff::{Timestamp, civil::Date, tz::TimeZone};
use rustix::fs::FileType;
use serde_json::{Value, json};
use tokio::task::spawn_blocking;

use super::tools::{Object, Tools};
use crate::store::{hex, inside::Inside, sha256};

/// Profiles that are remembered.
const MOST: usize = 64;
/// What of a request's set-up is about that request alone.
const REQUEST_ONLY: [&str; 10] = [
    "words",
    "run_id",
    "session",
    "sites",
    "chat_site",
    "site_link",
    "chat_went_on",
    "web_state",
    "describe",
    "began",
];
/// Where a profile keeps what its Jarvis is told, and whether the folders in it count too.
const PLACES: [(&str, bool); 2] = [("config", true), ("state/jarvis", false)];
/// Files that every request writes.
const WRITTEN: [&str; 3] = ["jsonl", "lock", "log"];
/// Folders in one another. Each holds a descriptor while it is looked through.
const DEEPEST: usize = 100;

/// By a mark for the profile as it was, the one used last at the end.
#[derive(Default)]
pub struct Described(Mutex<VecDeque<(String, Arc<Object>)>>);

impl Described {
    fn kept(&self) -> MutexGuard<'_, VecDeque<(String, Arc<Object>)>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn find(&self, mark: &str) -> Option<Arc<Object>> {
        let mut kept = self.kept();
        let at = kept.iter().position(|(of, _)| of == mark)?;
        let found = kept.remove(at)?;
        let said = found.1.clone();
        kept.push_back(found);
        Some(said)
    }

    fn keep(&self, mark: String, said: Arc<Object>) {
        let mut kept = self.kept();
        kept.retain(|(of, _)| *of != mark);
        kept.push_back((mark, said));
        while kept.len() > MOST {
            kept.pop_front();
        }
    }

    /// The instructions and tools that the profile's own Jarvis has for a request. `tools` may run
    /// these from then on, and no other.
    pub async fn of(&self, tools: &mut Tools, profile: &Path) -> anyhow::Result<Arc<Object>> {
        let (setup, folder) = (tools.setup().clone(), profile.to_owned());
        // The user's own day, where the page said where that is.
        let zone = setup.get("timezone").and_then(Value::as_str);
        let zone = zone.and_then(|zone| TimeZone::get(zone).ok());
        let zone = zone.unwrap_or_else(TimeZone::system);
        let today = zone.to_datetime(Timestamp::now()).date();
        let mark = spawn_blocking(move || mark(&folder, &setup, today)).await??;
        let said = if let Some(said) = self.find(&mark) {
            said
        } else {
            let said = tools.describe().await.ok();
            let said = Arc::new(said.context("the tools did not start")?);
            self.keep(mark, said.clone());
            said
        };
        tools.offer(said.get("tools").unwrap_or(&Value::Null));
        Ok(said)
    }
}

/// Changes with the day, the server's settings and the profile's files. An error: a folder of the
/// profile is a link.
fn mark(profile: &Path, setup: &Object, today: Date) -> io::Result<String> {
    let setup = setup.iter();
    let setup: BTreeMap<_, _> = setup
        .filter(|(name, _)| !REQUEST_ONLY.contains(&name.as_str()))
        .collect();
    let mut files = Vec::new();
    for (place, is_deep) in PLACES {
        match Inside::open(profile, place) {
            Ok(folder) => look(
                &folder,
                place,
                if is_deep { DEEPEST } else { 0 },
                &mut files,
            )?,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }
    }
    let name = profile.file_name().map(text).unwrap_or_default();
    let all = json!([name, today.to_string(), setup, files]);
    Ok(hex(&sha256(all.to_string().as_bytes())))
}

fn look(folder: &Inside, at: &str, deep: usize, files: &mut Vec<Value>) -> io::Result<()> {
    let mut names = folder.names()?.collect::<Result<Vec<_>, _>>()?;
    names.sort();
    for name in names {
        let Ok(about) = folder.info(&*name) else {
            continue; // it was only there for a moment
        };
        let shown = OsStr::from_bytes(&name);
        let path = format!("{at}/{}", text(shown));
        let ending = Path::new(shown).extension().and_then(OsStr::to_str);
        match FileType::from_raw_mode(about.st_mode) {
            FileType::RegularFile if !ending.is_some_and(|it| WRITTEN.contains(&it)) => {
                let changed = (about.st_mtime, about.st_mtime_nsec);
                files.push(json!([path, changed, about.st_size]));
            }
            FileType::Directory if deep > 0 => {
                // One that nobody may look into says no more than that it is there.
                if let Ok(inner) = folder.step(&*name) {
                    look(&inner, &path, deep - 1, files)?;
                }
            }
            _ => {}
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::symlink};

    use jarvis_system::folder::Private;
    use jiff::civil::date;

    use jarvis_model::stand::cases;

    use super::*;

    fn place() -> io::Result<Private> {
        Private::new(&std::env::temp_dir(), "jarvis-web-")
    }

    fn setup() -> Object {
        Object::from_iter([("window".to_owned(), 1.into())])
    }

    #[test]
    fn a_profile_has_another_mark_when_it_has_in_python() -> anyhow::Result<()> {
        let place = place()?;
        let (mut setup, today) = (setup(), date(2026, 1, 2));
        let mut before = mark(place.path(), &setup, today)?;
        for case in cases("described")? {
            let what = |at: usize| case[0][at].as_str().unwrap_or_default();
            let path = place.path().join(what(1));
            match what(0) {
                "write" => {
                    fs::create_dir_all(path.parent().context("no folder")?)?;
                    fs::write(path, what(2))?;
                }
                "folder" => fs::create_dir_all(path)?,
                "link" => symlink(place.path(), path)?,
                "remove" => fs::remove_file(path)?,
                "setup" => drop(setup.insert(what(1).to_owned(), "changed".into())),
                other => assert_eq!(other, "none"),
            }
            let now = mark(place.path(), &setup, today)?;
            assert_eq!(json!(now != before), case[1], "{case}");
            before = now;
        }
        assert_ne!(mark(place.path(), &setup, date(2026, 1, 3))?, before);
        Ok(())
    }

    #[test]
    fn a_profile_with_a_link_for_a_folder_has_no_mark() -> io::Result<()> {
        let (place, away) = (place()?, place()?);
        let today = date(2026, 1, 2);
        symlink(away.path(), place.path().join("config"))?;
        assert!(mark(place.path(), &setup(), today).is_err());
        fs::remove_file(place.path().join("config"))?;
        // Folders in one another without end do not end this program.
        let deep = place.path().join("config").join("d/".repeat(DEEPEST * 3));
        fs::create_dir_all(deep)?;
        assert!(mark(place.path(), &setup(), today).is_ok());
        Ok(())
    }

    #[test]
    fn the_profiles_used_last_are_remembered() {
        let described = Described::default();
        let said = Arc::new(Object::new());
        for number in 0..MOST {
            described.keep(number.to_string(), said.clone());
        }
        assert!(described.find("0").is_some());
        described.keep("more".to_owned(), said.clone());
        described.keep("more".to_owned(), said);
        assert!(described.find("1").is_none());
        for mark in ["0", "2", "more"] {
            assert!(described.find(mark).is_some(), "{mark}");
        }
        assert_eq!(described.kept().len(), MOST);
    }
}
