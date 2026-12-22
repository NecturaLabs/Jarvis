//! Why something was not done, in Jarvis's words or Spotify's.

use serde::Serialize;

use crate::facts::say;

/// What Python raises for it (`jarvis_host/spotify/errors.py`, `jarvis/operations.py`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    /// Nothing was wrong with Spotify: the request could not be done as asked.
    Operation,
    Spotify,
    NoDevice,
    Auth,
    Expired,
    /// It may or may not have been done, and is never sent again.
    Uncertain,
}

#[derive(Clone, Debug, Serialize)]
pub struct Failed {
    pub kind: Kind,
    #[serde(rename = "text")]
    pub words: String,
    /// Whether the words hold text Spotify sent.
    pub outside: bool,
    pub status: Option<u16>,
    pub reason: String,
    pub note: String,
}

impl Failed {
    pub fn new(kind: Kind, words: impl Into<String>) -> Self {
        Self {
            kind,
            words: words.into(),
            outside: false,
            status: None,
            reason: String::new(),
            note: String::new(),
        }
    }

    pub fn operation(words: impl Into<String>) -> Self {
        Self::new(Kind::Operation, words)
    }

    /// A refusal that lists names from Spotify, with what to do next.
    pub fn names(words: impl Into<String>, note: String) -> Self {
        Self {
            outside: true,
            note,
            ..Self::operation(words)
        }
    }

    pub fn uncertain() -> Self {
        Self::new(Kind::Uncertain, say("request", "uncertain", &[]))
    }

    pub fn is_login(&self) -> bool {
        matches!(self.kind, Kind::Auth | Kind::Expired)
    }
}

pub type Done<T> = Result<T, Failed>;
