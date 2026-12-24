//! The file that the voice keeps its conversation in (`jarvis_host/session.py`, ADR 0035), so that it goes on
//! after a restart.
//!
//! The file is read again before each request of the user, and written once it is known what of the reply was
//! heard. Each save has a name of its own. Where that is not the one this program knows, somebody else wrote
//! or deleted the file. Then what the file holds counts, and the turns that it never had follow it. A file
//! that cannot be read or written costs no request.

use std::{
    collections::HashSet,
    fs, io,
    path::{Path, PathBuf},
    time::Duration,
};

use jarvis_program::log::{Event, Level};
use jarvis_records::{bytes, new_session};
use jarvis_system::{state::Lock, until::Until};

use crate::{
    conversation::{Conversation, Exchange, state},
    talk::today,
};

const FILE: &str = "conversation.json";
/// How long a request waits for whoever holds the file.
const LOCK: Duration = Duration::from_secs(2);
/// What earlier versions kept beside it: the conversation of the chat window, and what it and the voice
/// told each other.
const CHAT: &str = "chat-conversation.json";
const TOLD: [&str; 2] = ["shared-turns.jsonl", "shared-turns.jsonl.lock"];

pub(crate) struct Shared {
    path: PathBuf,
    /// After so many seconds without a request what came from outside is dropped. 0 is never.
    idle: f64,
    /// The names of the turns that the file has.
    written: HashSet<String>,
}

/// What reading the file changed.
#[derive(Debug, Default, PartialEq)]
pub(crate) struct Read {
    /// How many turns there are now, when it was read again.
    pub turns: Option<usize>,
    /// It is another conversation than before.
    pub is_another: bool,
    /// How much was dropped as nobody went on for long.
    pub dropped: usize,
}

/// What came of a write over which somebody else had written.
#[derive(Debug, PartialEq)]
pub(crate) struct Merged {
    /// How many turns followed theirs.
    pub turns: usize,
    pub is_another: bool,
}

fn unusable(what: &'static str, error: &io::Error) {
    Event::new(Level::Warning, "agent.conversation.unusable", what)
        .error(format_args!("{:?}", error.kind()))
        .write();
}

fn random() -> io::Result<String> {
    let random = bytes::random::<8>().map_err(io::Error::other)?;
    Ok(bytes::hex(&random))
}

impl Shared {
    pub fn new(folder: &Path, idle: f64) -> Self {
        Self {
            path: folder.join(FILE),
            idle,
            written: HashSet::new(),
        }
    }

    /// Takes over what an earlier version left, once.
    pub fn adopt(&self) {
        if let Err(error) = self.adopts() {
            unusable(
                "The conversation of the chat window was not taken over",
                &error,
            );
        }
        for old in TOLD {
            match fs::remove_file(self.path.with_file_name(old)) {
                Err(error) if error.kind() != io::ErrorKind::NotFound => {
                    unusable("A file of an earlier version stays", &error);
                }
                _ => {}
            }
        }
    }

    fn adopts(&self) -> io::Result<()> {
        let chat = self.path.with_file_name(CHAT);
        if self.path.exists() || !chat.exists() {
            return Ok(());
        }
        let _held = self.held()?;
        if self.path.exists() {
            return Ok(());
        }
        let Some(mut read) = state(&chat).begin()? else {
            return Ok(()); // it was damaged and is set aside
        };
        read.insert("revision".into(), random()?.into());
        state(&self.path).write(&read)?;
        fs::remove_file(&chat)
    }

    fn held(&self) -> io::Result<Lock> {
        let held = state(&self.path).lock(Until::after(LOCK))?;
        held.ok_or_else(|| io::ErrorKind::WouldBlock.into())
    }

    /// Brings a conversation up to date before a request, and gives it a session when it `needs` one.
    pub fn pull(&mut self, mine: &mut Conversation, needs_session: bool) -> Read {
        let mut read = Read::default();
        if let Err(error) = self.pulls(mine, needs_session, &mut read) {
            unusable("The conversation could not be read or begun", &error);
        }
        read
    }

    fn pulls(
        &mut self,
        mine: &mut Conversation,
        needs_session: bool,
        read: &mut Read,
    ) -> io::Result<()> {
        let _held = self.held()?;
        if let Some((theirs, is_another)) = self.newer(mine)? {
            self.takes(mine, theirs);
            (read.turns, read.is_another) = (Some(mine.turns.len()), is_another);
        }
        if self.idle > 0.0 && mine.saved_at > 0.0 && today() - mine.saved_at > self.idle {
            read.dropped = mine.drop_outside();
        }
        if needs_session && mine.session.is_empty() {
            mine.session = new_session().map_err(io::Error::other)?;
            self.write(mine)?;
        }
        Ok(())
    }

    /// Puts theirs in the place of mine, and after it what it never had. The names of theirs are known.
    fn takes(&mut self, mine: &mut Conversation, mut theirs: Conversation) -> usize {
        let new = self.unwritten(mine);
        self.known(&theirs);
        let count = new.len();
        theirs.turns.extend(new);
        *mine = theirs;
        count
    }

    fn unwritten(&self, mine: &Conversation) -> Vec<Exchange> {
        let is_new = |name: &String| !name.is_empty() && !self.written.contains(name);
        let turns = mine.turns.iter().filter(|turn| is_new(&turn.name));
        turns.cloned().collect()
    }

    fn known(&mut self, written: &Conversation) {
        self.written = written.turns.iter().map(|turn| turn.name.clone()).collect();
    }

    /// What the file holds, when that is not `mine`, and whether it is another conversation.
    fn newer(&mut self, mine: &mut Conversation) -> io::Result<Option<(Conversation, bool)>> {
        let is_there = fs::symlink_metadata(&self.path).is_ok();
        let Some(read) = state(&self.path).begin()? else {
            if mine.revision.is_empty() {
                return Ok(None);
            }
            if is_there {
                self.write(mine)?; // it was damaged and is set aside
                return Ok(None);
            }
            return Ok(Some((Conversation::new(mine.budget), true)));
        };
        let theirs = Conversation::of_the_voice(&read, mine.budget);
        let is_another = theirs.era != mine.era;
        Ok((theirs.revision != mine.revision).then_some((theirs, is_another)))
    }

    fn write(&mut self, mine: &mut Conversation) -> io::Result<()> {
        let before = (
            std::mem::replace(&mut mine.revision, random()?),
            mine.saved_at,
        );
        mine.saved_at = today();
        if let Err(error) = mine.save_at(&self.path, mine.saved_at) {
            (mine.revision, mine.saved_at) = before; // it was not written
            return Err(error);
        }
        self.known(mine);
        Ok(())
    }

    /// Writes a conversation after a request.
    pub fn push(&mut self, mine: &mut Conversation) -> Option<Merged> {
        self.pushes(mine).unwrap_or_else(|error| {
            unusable("The conversation could not be written", &error);
            None
        })
    }

    fn pushes(&mut self, mine: &mut Conversation) -> io::Result<Option<Merged>> {
        let _held = self.held()?;
        let theirs = self.newer(mine)?;
        let merged = theirs.map(|(theirs, is_another)| Merged {
            turns: self.takes(mine, theirs),
            is_another,
        });
        self.write(mine)?;
        Ok(merged)
    }

    /// Writes a conversation that begins anew over whatever the file holds.
    pub fn replace(&mut self, mine: &mut Conversation) {
        if let Err(error) = self.replaces(mine) {
            unusable(
                "The conversation could not be forgotten in its file",
                &error,
            );
        }
    }

    fn replaces(&mut self, mine: &mut Conversation) -> io::Result<()> {
        let _held = self.held()?;
        mine.era = random()?;
        self.write(mine)
    }
}

#[cfg(test)]
mod tests {
    use std::{fs::Permissions, os::unix::fs::PermissionsExt as _};

    use serde_json::{Value, json};
    use tempfile::TempDir;

    use super::*;

    fn turn(request: &str) -> Exchange {
        Exchange {
            request: request.into(),
            name: Exchange::new_name(),
            ..Exchange::default()
        }
    }

    fn asked(all: &Conversation) -> Vec<&str> {
        all.turns.iter().map(|turn| &*turn.request).collect()
    }

    /// A side that shares the file, and what it knows of the conversation.
    struct Side(Shared, Conversation);

    impl Side {
        fn new(folder: &TempDir) -> Self {
            Self(Shared::new(folder.path(), 900.0), Conversation::new(9000))
        }

        fn pull(&mut self, needs_session: bool) -> Read {
            self.0.pull(&mut self.1, needs_session)
        }

        fn says(&mut self, request: &str) -> Option<Merged> {
            self.1.turns.push(turn(request));
            self.0.push(&mut self.1)
        }
    }

    #[test]
    fn two_that_write_at_once_lose_no_turn_and_have_one_session() {
        let folder = TempDir::new().unwrap();
        let (mut one, mut other) = (Side::new(&folder), Side::new(&folder));
        assert_eq!(one.pull(true), Read::default());
        assert_eq!(other.pull(true).turns, Some(0));
        assert!(!one.1.session.is_empty() && one.1.session == other.1.session);
        assert_eq!(one.says("a"), None);
        let merged = Merged {
            turns: 1,
            is_another: false,
        };
        assert_eq!(other.says("b"), Some(merged));
        assert_eq!(asked(&other.1), ["a", "b"]);
        assert_eq!(one.pull(false).turns, Some(2));
        assert_eq!(asked(&one.1), ["a", "b"]);
        // The one that forgets begins another conversation for both.
        one.1.clear();
        one.0.replace(&mut one.1);
        assert!(one.1.session.is_empty());
        let read = other.pull(false);
        assert!(read.is_another && read.turns == Some(0) && other.1.is_empty());
    }

    #[test]
    fn a_turn_that_could_not_be_written_is_written_with_the_next() {
        let folder = TempDir::new().unwrap();
        let mut one = Side::new(&folder);
        one.says("a");
        let held = one.0.held().unwrap();
        assert_eq!(one.says("b"), None); // it waited for the lock in vain
        drop(held);
        let mut other = Side::new(&folder);
        other.pull(false);
        assert_eq!(asked(&other.1), ["a"]);
        other.says("c");
        assert_eq!(one.pull(false).turns, Some(3));
        assert_eq!(asked(&one.1), ["a", "c", "b"]);
        one.says("d");
        other.pull(false);
        assert_eq!(asked(&other.1), ["a", "c", "b", "d"]);
    }

    #[test]
    fn what_came_from_outside_goes_after_a_long_silence() {
        let folder = TempDir::new().unwrap();
        let mut one = Side::new(&folder);
        for (request, outside, is_private) in [
            ("own", "", false),
            ("page", "web", false),
            ("file", "file", true),
        ] {
            one.1.turns.push(Exchange {
                outside: outside.into(),
                is_private,
                ..turn(request)
            });
        }
        (one.1.summary, one.1.is_summary_outside) = ("Of a page.".into(), true);
        one.0.push(&mut one.1);
        assert_eq!(one.pull(false).dropped, 0);
        one.1.saved_at -= 901.0;
        assert_eq!(one.pull(false).dropped, 3);
        assert_eq!((asked(&one.1), &*one.1.summary), (vec!["own"], ""));
        assert!(!one.1.is_summary_outside);
        // Unless it is to stay.
        let mut other = Side::new(&folder);
        other.0.idle = 0.0;
        other.pull(false);
        other.1.saved_at = 1.0;
        assert_eq!((other.pull(false).dropped, other.1.turns.len()), (0, 3));
    }

    #[test]
    fn the_chat_window_is_taken_over_once() {
        let folder = TempDir::new().unwrap();
        let chat = folder.path().join(CHAT);
        let old = |request: &str| {
            let old = json!({"version": 1, "turns": [{"request": request}]});
            state(&chat).write(&old).unwrap();
            fs::write(folder.path().join(TOLD[0]), "x").unwrap();
        };
        old("typed");
        let mut one = Side::new(&folder);
        one.0.adopt();
        assert_eq!(one.pull(false).turns, Some(1));
        assert_eq!(asked(&one.1), ["typed"]);
        assert!(!chat.exists() && !folder.path().join(TOLD[0]).exists());
        let kept = fs::metadata(folder.path().join(FILE)).unwrap();
        assert_eq!(kept.permissions().mode() & 0o777, 0o600);
        old("later");
        one.0.adopt();
        assert_eq!(one.pull(false).turns, None);
        let kept: Value = serde_json::from_slice(&fs::read(&chat).unwrap()).unwrap();
        assert_eq!(kept["turns"][0]["request"], "later");
        // Neither what others may write nor what cannot be read is taken over. The other old file goes.
        for is_folder in [false, true] {
            let folder = TempDir::new().unwrap();
            let chat = folder.path().join(CHAT);
            if is_folder {
                fs::create_dir(&chat).unwrap();
            } else {
                fs::write(&chat, kept.to_string()).unwrap();
                fs::set_permissions(&chat, Permissions::from_mode(0o666)).unwrap();
            }
            fs::write(folder.path().join(TOLD[0]), "x").unwrap();
            let mut one = Side::new(&folder);
            one.0.adopt();
            assert_eq!(one.pull(false).turns, None, "{is_folder}");
            assert!(!folder.path().join(TOLD[0]).exists());
        }
    }

    #[test]
    fn a_chat_that_cannot_be_taken_over_keeps_no_old_file() {
        let folder = TempDir::new().unwrap();
        fs::create_dir(folder.path().join(CHAT)).unwrap();
        for old in TOLD {
            fs::write(folder.path().join(old), "x").unwrap();
        }
        let mut one = Side::new(&folder);
        one.0.adopt();
        assert_eq!(one.pull(false).turns, None);
        assert!(TOLD.iter().all(|old| !folder.path().join(old).exists()));
    }
}
