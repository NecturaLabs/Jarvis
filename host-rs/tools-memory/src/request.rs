//! Whose request a call belongs to, and whose memories it is about.
//!
//! The caller says it with each call. What it leaves out, or says in a way that is not known here,
//! is no reason to guess: the call is refused.

use std::{fs, os::unix::fs::MetadataExt as _, path::Path};

use jarvis_settings::folders::{Folders, real};
use serde_json::Value;

use crate::{Failed, facts::refused};

/// Who asked. None of it is optional.
#[derive(Clone, Copy)]
pub struct Asker {
    /// The user asked for it directly.
    owner_asked: bool,
    /// It was heard in PC audio.
    heard: bool,
    /// It was scheduled earlier.
    scheduled: bool,
}

impl Asker {
    pub fn read(said: &Value) -> Option<Self> {
        let fact = |name: &str| said.get(name)?.as_bool();
        Some(Self {
            owner_asked: fact("owner_asked")?,
            heard: fact("heard")?,
            scheduled: fact("scheduled")?,
        })
    }

    /// An error for all but the user's own request: the end of the name that the reason has.
    pub fn own(self) -> Result<(), &'static str> {
        match (self.heard, self.scheduled) {
            _ if self.owner_asked && !self.scheduled => Ok(()),
            (true, _) => Err("_heard"),
            (_, true) => Err("_scheduled"),
            _ => Err(""),
        }
    }
}

/// What is known of a request. None of it is optional.
#[derive(Clone, Copy)]
pub struct Facts {
    asker: Asker,
    /// Outside text came into it, or into the conversation it remembers.
    outside: bool,
    /// PC audio played just before it, so what was heard may not have been the user.
    pub overlap: bool,
    /// It was told already that nothing is kept.
    pub told_empty: bool,
}

impl Facts {
    pub fn read(said: &Value) -> Option<Self> {
        let fact = |name: &str| said.get(name)?.as_bool();
        Some(Self {
            asker: Asker::read(said)?,
            outside: fact("outside")?,
            overlap: fact("overlap")?,
            told_empty: fact("told_empty")?,
        })
    }

    /// Whether it is the user's own request, made now.
    pub fn is_own(self) -> bool {
        self.asker.own().is_ok()
    }

    /// Whether somebody heard in PC audio asked, with the user's leave.
    pub fn is_heard(self) -> bool {
        self.asker.heard
    }

    /// Refuses all but the user's own request. `what` is `change` or `read`.
    pub fn own(self, what: &str) -> Result<(), Failed> {
        let asked = self.asker.own();
        asked.map_err(|because| Failed::refused(refused(&format!("{what}{because}"))))
    }

    /// What it was instead of the user's own request, if that is known.
    pub fn instead(self) -> &'static str {
        let because = self.asker.own().err().unwrap_or_default();
        because.trim_start_matches('_')
    }

    /// Whether what it saves is marked as saved beside outside text.
    pub fn marks(self) -> bool {
        self.outside || self.asker.heard
    }
}

/// Whose memories these are.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Whose {
    /// Those of the user who runs Jarvis.
    Owner,
    /// Those of an account of Jarvis Web.
    Account,
}

impl Whose {
    pub fn read(said: &Value) -> Option<Self> {
        match said.as_str()? {
            "owner" => Some(Self::Owner),
            "account" => Some(Self::Account),
            _ => None,
        }
    }

    /// How a text calls them.
    pub fn person(self) -> &'static str {
        match self {
            Self::Owner => "owner",
            Self::Account => "user",
        }
    }

    /// Whether `file` may be theirs. The path alone says nothing: a call for an account never gets
    /// the owner's file, whatever the way that leads there, and one for the owner no account's.
    pub fn may_use(self, file: &Path) -> bool {
        match self {
            Self::Owner => !is_of_account(file),
            Self::Account => {
                Folders::of_user().is_some_and(|folders| self.may_have(file, &folders))
            }
        }
    }

    /// The same for the user with these folders, for what Jarvis keeps and for the settings.
    pub fn may_have(self, file: &Path, folders: &Folders) -> bool {
        self == Self::Owner
            || ![&folders.state, &folders.config].iter().any(|home| {
                let own = home.join("jarvis-host");
                // The sandbox is the owner's trial of Jarvis, with files of its own.
                is_in(file, &own.join("sandbox")) || is_in(file, &own)
            })
    }
}

/// Whether `file` is one of those in `own`, whatever it is called where it was asked for.
fn is_in(file: &Path, own: &Path) -> bool {
    let same = |one: &Path, other: &Path| match (fs::metadata(one), fs::metadata(other)) {
        (Ok(one), Ok(other)) => (one.dev(), one.ino()) == (other.dev(), other.ino()),
        _ => one == other,
    };
    // Nothing of an account is ever in that folder itself, nor is a link to it an account's.
    file.parent().is_none_or(|folder| same(folder, own))
        || file
            .file_name()
            .is_none_or(|name| same(file, &own.join(name)))
        || fs::read_dir(own)
            .into_iter()
            .flatten()
            .flatten()
            .any(|one| same(file, &one.path()))
}

/// Whether `file` is where Jarvis Web keeps those of an account, in `profiles/<account>`
/// (`jarvis_host/webchat/profile.py`, `runs.py`).
fn is_of_account(file: &Path) -> bool {
    let file = real(file);
    let mut above = file.ancestors().skip(1);
    let mut name = || above.next().and_then(Path::file_name)?.to_str();
    let (app, kind, _account, all) = (name(), name(), name(), name());
    app == Some("jarvis") && matches!(kind, Some("state" | "config")) && all == Some("profiles")
}
