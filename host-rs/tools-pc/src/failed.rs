//! Why a call did not do what it was asked.

use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Kind {
    /// Tried, or not worth trying.
    Failed,
    /// Not allowed by the user's own boundaries: nothing was tried.
    Refused,
    /// The passage to change is not there, or there more than once.
    Passage,
}

#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
pub struct Failed {
    pub kind: Kind,
    /// In words for the model.
    pub text: String,
    /// Jarvis's own words beside them, or none.
    pub note: String,
}

impl Failed {
    pub fn new(text: impl Into<String>) -> Self {
        Self {
            kind: Kind::Failed,
            text: text.into(),
            note: String::new(),
        }
    }

    pub fn refused(text: impl Into<String>) -> Self {
        Self {
            kind: Kind::Refused,
            ..Self::new(text)
        }
    }

    #[must_use]
    pub fn passage(self) -> Self {
        Self {
            kind: Kind::Passage,
            ..self
        }
    }

    #[must_use]
    pub fn note(self, note: impl Into<String>) -> Self {
        Self {
            note: note.into(),
            ..self
        }
    }
}
