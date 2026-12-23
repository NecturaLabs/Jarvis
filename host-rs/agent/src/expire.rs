//! Deletes what Jarvis kept longer than the user wants (`expire_kept` of `jarvis_host/privacy.py`), at the
//! start of a program that answers requests.

use std::{
    collections::HashMap,
    fs, io,
    path::{Path, PathBuf},
    sync::LazyLock,
    time::{Duration, SystemTime},
};

use jarvis_local::auditlog::AuditLog;
use jarvis_program::log::{Event, Level};
use jarvis_services::Place;
use jarvis_system::{state::State, until::Until};
use regex::Regex;
use serde_json::Value;

use crate::audit::rules;

const DAY_S: u64 = 86_400;
/// What the voice and the chat go on with. They write it under its lock.
const SHARED: &str = "conversation.json";
/// How long that lock is waited for.
const LOCK: Duration = Duration::from_secs(2);
const CHAT: &str = "chat-conversation.json";
const TYPED: &str = "chat-history";
const EDITORS: &str = "acp-sessions";
const FOLDERS: [&str; 4] = ["chat-archive", "chat-pictures", "recordings", "wake-clips"];
const TRANSCRIPTS: &str = "transcripts";
const PICTURES: &str = "pictures";
const SANDBOX: &str = "sandbox";
/// What the name of a damaged file gets when it is set aside, now or by an earlier release.
const SET_ASIDE: [&str; 3] = [".bad-", ".unreadable-", ".damaged"];

/// Deletes what was last written before the days that `[privacy] keep_days` names, and returns how many
/// files and sessions went. Notes, reminders, the memory and the settings stay until the user removes them.
/// What cannot be deleted stays, and the log says so.
pub fn expire(place: &Place, privacy: &Value, now: SystemTime) -> usize {
    let days = privacy["keep_days"].as_u64().unwrap_or_default();
    let kept = days.checked_mul(DAY_S).map(Duration::from_secs);
    let Some(cutoff) = kept
        .filter(|_| days > 0)
        .and_then(|kept| now.checked_sub(kept))
    else {
        return 0;
    };
    let state = Path::new(&place.state);
    let log = AuditLog {
        state,
        rules: rules(privacy),
    };
    if let Err(error) = log.expire() {
        stays(&error);
    }
    let old = Old { state, cutoff };
    let mut transcripts = vec![state.join(TRANSCRIPTS)];
    if !place.sandbox {
        transcripts.push(state.join(SANDBOX).join(TRANSCRIPTS));
    }
    let files = FOLDERS
        .iter()
        .flat_map(|folder| old.within(&state.join(folder)))
        .chain([CHAT, TYPED].map(|name| state.join(name)))
        .chain([SHARED, CHAT].into_iter().flat_map(|name| old.copies(name)))
        .chain(transcripts.iter().flat_map(|folder| old.within(folder)))
        .chain(
            transcripts
                .iter()
                .flat_map(|folder| old.within(&folder.join(PICTURES))),
        );
    let gone = files.filter(|file| old.goes(file)).count() + old.sessions() + old.shared();
    if gone > 0 {
        let line = "Files older than the days they are kept were deleted";
        Event::new(Level::Info, "agent.kept.expired", line)
            .count("count", gone as u64)
            .write();
    }
    gone
}

fn stays(error: &io::Error) {
    if error.kind() != io::ErrorKind::NotFound {
        let line = "Something older than the days it is kept could not be deleted";
        Event::new(Level::Warning, "agent.kept.stayed", line)
            .error(format_args!("{:?}", error.kind()))
            .write();
    }
}

struct Old<'a> {
    state: &'a Path,
    cutoff: SystemTime,
}

impl Old<'_> {
    /// What is in a folder. Nothing when it, or the one it is in, is a link: what that leads to is not
    /// Jarvis's to delete.
    fn within(&self, folder: &Path) -> Vec<PathBuf> {
        let above = folder.parent().filter(|above| *above != self.state);
        if above.into_iter().chain([folder]).any(Path::is_symlink) {
            return Vec::new();
        }
        let found = fs::read_dir(folder).into_iter().flatten().flatten();
        found.map(|entry| entry.path()).collect()
    }

    /// The copies of a file that were set aside.
    fn copies(&self, name: &str) -> Vec<PathBuf> {
        let is_copy = |file: &PathBuf| {
            let end = file
                .file_name()
                .and_then(|file| file.to_str()?.strip_prefix(name));
            end.is_some_and(|end| SET_ASIDE.iter().any(|mark| end.starts_with(mark)))
        };
        let found = fs::read_dir(self.state).into_iter().flatten().flatten();
        found.map(|entry| entry.path()).filter(is_copy).collect()
    }

    /// Deletes a file that is old enough. Never a folder, nor a link.
    fn goes(&self, file: &Path) -> bool {
        let deleted = fs::symlink_metadata(file).and_then(|found| {
            let goes = found.is_file() && found.modified()? < self.cutoff;
            if goes {
                fs::remove_file(file)?;
            }
            Ok(goes)
        });
        deleted.unwrap_or_else(|error| {
            stays(&error);
            false
        })
    }

    /// Deletes the conversations of editors that are old enough, each with all its files. One counts from
    /// its main file, which is written after each reply, or else from the newest of what is left.
    fn sessions(&self) -> usize {
        static SESSION: LazyLock<Regex> = LazyLock::new(|| {
            Regex::new(r"\A(jarvis-[0-9a-f]{12})(\.json\z|\.)").expect("a pattern")
        });
        let mut found: HashMap<String, (Option<SystemTime>, SystemTime, Vec<PathBuf>)> =
            HashMap::new();
        let folder = self.state.join(EDITORS);
        for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
            let (name, path) = (entry.file_name(), entry.path());
            let Some(named) = name.to_str().and_then(|name| SESSION.captures(name)) else {
                continue;
            };
            let written = fs::symlink_metadata(&path).and_then(|found| found.modified());
            let Ok(written) = written else { continue };
            let session = found
                .entry(named[1].to_owned())
                .or_insert((None, written, Vec::new()));
            session.1 = session.1.max(written);
            if &named[2] == ".json" {
                session.0 = Some(written);
            }
            session.2.push(path);
        }
        let old = found
            .into_values()
            .filter(|(main, newest, _)| main.unwrap_or(*newest) < self.cutoff);
        old.filter(|(.., files)| {
            let gone = files.iter().try_for_each(fs::remove_file);
            gone.inspect_err(stays).is_ok()
        })
        .count()
    }

    /// Deletes the conversation that the voice and the chat share. One of them may be writing it.
    fn shared(&self) -> usize {
        let path = self.state.join(SHARED);
        if !path.exists() {
            return 0;
        }
        let file = State {
            path: &path,
            version: 0,
        };
        match file.lock(Until::after(LOCK)) {
            Ok(Some(_held)) => usize::from(self.goes(&path)),
            Ok(None) => {
                stays(&io::ErrorKind::WouldBlock.into());
                0
            }
            Err(error) => {
                stays(&error);
                0
            }
        }
    }
}
