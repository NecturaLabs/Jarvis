//! Why a call of a web request's tools did not do what was asked.

use std::{borrow::Cow, time::Duration};

use jarvis_agent::tool::{Failed, How, OWN};

/// Which way it failed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Why {
    /// It was tried and did not work.
    Failed,
    /// It may not be done, or not yet.
    Refused,
    /// The exact replacement can be made once the model sends its code back.
    Review,
    /// A page or report that the user's words leave out. It says nothing about the rest of the work.
    Extra,
    /// It may or may not have been done.
    Uncertain,
    /// It ended with its request, or was withdrawn.
    Stopped,
    /// A fault of Jarvis.
    Broken,
}

/// A call without a result: what the model reads of it, and what the engine calls it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct No {
    pub why: Why,
    pub text: Cow<'static, str>,
    /// What kind of reason it is, for the engine. Empty for none of its own.
    pub category: &'static str,
    /// Where its words come from, and Jarvis's own beside words of others.
    pub origin: String,
    pub note: String,
    /// How long it took that is not the request's own time.
    pub waited: Duration,
}

impl From<Failed> for No {
    fn from(failed: Failed) -> Self {
        let (why, usual) = match failed.how {
            How::Failed => (Why::Failed, ""),
            How::Refused => (Why::Refused, ""),
            // The model has to see something first.
            How::Nudged => (Why::Refused, "incomplete"),
            How::Stopped => (Why::Stopped, ""),
            How::Uncertain => (Why::Uncertain, ""),
            How::Broken => (Why::Broken, ""),
        };
        let category = match failed.category {
            "" => usual,
            category => category,
        };
        Self {
            origin: failed.origin,
            note: failed.note,
            waited: failed.waited,
            ..Self::new(why, failed.why, category)
        }
    }
}

impl No {
    pub fn new(why: Why, text: impl Into<Cow<'static, str>>, category: &'static str) -> Self {
        let text = text.into();
        Self {
            why,
            text,
            category,
            origin: OWN.into(),
            note: String::new(),
            waited: Duration::ZERO,
        }
    }

    /// Whether the call failed or was refused itself. One that was stopped, or of which nobody knows what
    /// it did, says nothing of a file or a page, and a review or an extra page is no failure of the work.
    pub fn is_an_answer(&self) -> bool {
        matches!(self.why, Why::Failed | Why::Refused)
    }

    pub fn refused(text: impl Into<Cow<'static, str>>, category: &'static str) -> Self {
        Self::new(Why::Refused, text, category)
    }
}
