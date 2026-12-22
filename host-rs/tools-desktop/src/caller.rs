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
}

impl Caller {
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
    if caller.is_some_and(Caller::may_act) {
        return Ok(());
    }
    Err(Failed::refused(say("owner", "only", &[("action", action)])))
}
