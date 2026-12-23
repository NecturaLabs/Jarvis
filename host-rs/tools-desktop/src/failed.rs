//! Why a call did not do what it was asked.

use serde::Serialize;

use crate::windows::Identity;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    /// Tried, or not worth trying.
    Operation,
    /// Not allowed, and nothing was tried.
    Refused,
    /// Nobody wants it any more, and nothing was left behind.
    Stopped,
    /// It may have been done.
    Uncertain,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Failed {
    pub kind: Kind,
    /// In words for the model.
    pub text: String,
    /// Jarvis's own words beside them, or none.
    pub note: String,
    /// Whether the text holds words of another program.
    pub outside: bool,
    /// Every window, when they were read before it failed. Python forgets by it what a closed one was.
    pub open: Option<Vec<Identity>>,
}

impl Failed {
    pub fn new(text: impl Into<String>) -> Self {
        Self {
            kind: Kind::Operation,
            text: text.into(),
            note: String::new(),
            outside: false,
            open: None,
        }
    }

    pub fn stopped(text: impl Into<String>) -> Self {
        Self {
            kind: Kind::Stopped,
            ..Self::new(text)
        }
    }

    pub fn uncertain(text: impl Into<String>) -> Self {
        Self {
            kind: Kind::Uncertain,
            ..Self::new(text)
        }
    }

    pub fn refused(text: impl Into<String>) -> Self {
        Self {
            kind: Kind::Refused,
            ..Self::new(text)
        }
    }

    /// The text names a program by its own words, and the note says in Jarvis's what to do.
    #[must_use]
    pub fn outside(self, note: impl Into<String>) -> Self {
        Self {
            note: note.into(),
            outside: true,
            ..self
        }
    }
}
