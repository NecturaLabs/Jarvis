//! Whose request a call comes from. Python refuses first, and says in its own words why.

use serde::Deserialize;

use crate::{facts::say, failed::Failed};

/// What Python knows of the request (`jarvis.operations.Request`).
#[derive(Clone, Debug, Deserialize)]
pub struct Caller {
    /// Heard in what the PC plays, and not from the user.
    foreign: bool,
    /// The user lets those they hear act for them.
    delegated: bool,
    /// Heard so, while everything it can change is a sandbox's.
    sandboxed: bool,
    /// Which note began it, when no words of the user's did.
    noted: String,
    /// It runs because a job fell due.
    #[serde(default)]
    scheduled: bool,
    /// The PC played something that may have been taken for the user's words. One that does not say so may
    /// have.
    #[serde(default = "yes")]
    overlap: bool,
}

fn yes() -> bool {
    true
}

impl Caller {
    /// Whether it was heard in what the PC plays.
    pub fn is_foreign(&self) -> bool {
        self.foreign
    }

    fn is_users(&self) -> bool {
        (!self.foreign || self.sandboxed) && !matches!(&*self.noted, "timed_out" | "closed")
    }

    /// The user's own request, or one that they let act for them.
    fn may_act(&self) -> bool {
        self.is_users() || self.delegated
    }
}

/// Refuses `action` ("take a screenshot") to all but the user and those who may act for them. A call
/// that does not say whose it is has none.
pub fn may_act(caller: Option<&Caller>, action: &str) -> Result<(), Failed> {
    only(caller.is_some_and(Caller::may_act), action)
}

/// Refuses `action` to all but the user, asking for it now.
pub fn asked_now(caller: Option<&Caller>, action: &str) -> Result<(), Failed> {
    let now = |caller: &Caller| caller.is_users() && !caller.scheduled;
    only(caller.is_some_and(now), action)
}

/// Refuses `action` to all but what the user said just now, as nothing asks them first.
pub fn own_words_only(caller: Option<&Caller>, action: &str) -> Result<(), Failed> {
    only(own_words(caller), action)
}

/// Whether it is what the user said just now, and nobody else and no job.
pub fn own_words(caller: Option<&Caller>) -> bool {
    caller.is_some_and(|caller| caller.is_users() && !caller.scheduled && !caller.overlap)
}

fn only(may: bool, action: &str) -> Result<(), Failed> {
    if may {
        return Ok(());
    }
    Err(Failed::refused(say("owner", "only", &[("action", action)])))
}
