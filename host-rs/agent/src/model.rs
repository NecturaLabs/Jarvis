//! What a request needs of the model. Who asks it is someone else's.

use std::time::Duration;

use jarvis_system::scope::Stop;
use serde_json::Value;

/// A piece of an answer as it is written.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Piece<'a> {
    /// So many characters of its thinking.
    Thought(usize),
    Words(&'a str),
    /// More of its call number `at`. Only the first piece has the name.
    Call {
        at: usize,
        name: &'a str,
        arguments: &'a str,
    },
}

/// Why there is no answer.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum NoAnswer {
    Stopped,
    /// The question does not fit into the window. With the tokens that the server counted.
    TooLong(Option<u64>),
    /// The server is off, its file is gone, or the PC has no memory left for it.
    Off,
    Missing,
    NoRoom,
    /// Another machine serves it, and does not answer.
    Far,
    Lost,
}

impl NoAnswer {
    /// For the audit log.
    pub fn words(&self) -> &'static str {
        match self {
            Self::Stopped => "the request ended",
            Self::TooLong(_) => "the question does not fit into the window",
            Self::Off => "the model server is off",
            Self::Missing => "the model's file is missing",
            Self::NoRoom => "too little memory is free for the model",
            Self::Far => "the remote model server does not answer",
            Self::Lost => "the model server does not answer",
        }
    }

    /// Whether asking again helps nothing.
    pub fn lasts(&self) -> bool {
        matches!(self, Self::Off | Self::Missing | Self::NoRoom)
    }
}

/// How long an answer may take.
#[derive(Clone, Copy, Debug)]
pub struct Patience {
    pub answer: Duration,
    /// On top, for a model that loads first.
    pub load: Duration,
}

pub trait Model: Sync {
    /// Whether it is in memory. None where that is not known.
    fn is_loaded(&self) -> Option<bool>;

    /// Asks it, and waits. The answer is its message with `finish_reason`, `usage` and `timings`
    /// beside. `hear` gets it as it is written, for a front that shows it.
    fn ask(
        &self,
        body: &Value,
        patience: Patience,
        stop: &Stop,
        hear: Option<&mut (dyn FnMut(Piece<'_>) + Send)>,
    ) -> Result<Value, NoAnswer>;
}
