//! How Jarvis carries out a request: the prompt, the turns with the model, the checks before a tool
//! runs and on what an answer claims, and the summaries that keep a long request in the window.
//!
//! Nothing here draws, signs in or opens a connection. The program around it does.
#![forbid(unsafe_code)]

mod abilities;
pub mod agent;
pub mod claims;
pub mod conversation;
pub mod given;
mod host;
mod numbers;
pub mod openers;
mod questions;
mod redact;
mod searches;
pub mod sentences;
mod settings;
mod test_summary;
mod text;
pub mod tools;

pub use abilities::{Abilities, Status};
pub use conversation::{Conversation, now};
pub use given::Given;
pub use host::{
    Call, Clock, Host, Interaction, Model, ModelError, Origin, Original, Steer, Store, Submission,
    Tools, Workspace, steers,
};
pub use numbers::{figures, grouped};
pub use questions::{asks, questions};
pub use redact::redacted;
pub use searches::SearchLimits;
pub use settings::Settings;
pub use test_summary::test_summary;
pub use text::{clean, inert};
