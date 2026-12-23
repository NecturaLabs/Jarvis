//! The model as `jarvis_filter` needs it.

use jarvis_tools_web::wire::Later;
use serde_json::Value;

/// No answer of the model came.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum NoAnswer {
    Stopped,
    Failed,
}

/// The model, with its next free turn for this request.
pub trait Asks: Send + Sync {
    /// Puts a question of `jarvis_filter` to it, which holds the messages, the only tool and how
    /// long the answer may be, and gives the message it answers with.
    fn ask(&self, question: Value) -> Later<'_, Result<Value, NoAnswer>>;
}
