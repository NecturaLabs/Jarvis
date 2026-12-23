//! What a request needs of the model. `server.rs` is the one of the settings.

use std::{sync::Arc, time::Duration};

use jarvis_model::fault::Fault;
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
    ) -> Result<Value, Fault>;
}

impl<M: Model + Send + ?Sized> Model for Arc<M> {
    fn is_loaded(&self) -> Option<bool> {
        (**self).is_loaded()
    }

    fn ask(
        &self,
        body: &Value,
        patience: Patience,
        stop: &Stop,
        hear: Option<&mut (dyn FnMut(Piece<'_>) + Send)>,
    ) -> Result<Value, Fault> {
        (**self).ask(body, patience, stop, hear)
    }
}
