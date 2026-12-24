//! Whether a tool call may run (ADR 0086).
//!
//! [`decide`] is given a call, what the tool is, the request it belongs to and the settings. It says
//! that the call runs, or refuses it with the words the model reads, and gives the lines the audit log
//! keeps. It runs nothing and reads no file. What it is not told, or cannot read, it refuses. What the
//! user's words allow in a web chat is in [`web`].

mod decide;
mod facts;
mod listing;
mod owner;
mod path;
mod refusal;
pub mod request;
mod shown;
pub mod web;
pub mod wire;
mod workspace;

pub use decide::{Call, Decision, Profile, Room, Settings, Switch, Tool, decide, limited, steered};
pub use listing::{printed_paths, read_path, unprinted};
pub use owner::OwnerOnly;
pub use refusal::Refusal;
pub use request::{Args, Heard, Place, Reference, Request};
pub use shown::{digest, digested, kept};
pub use workspace::{is_from_outside, source as names_a_file};

/// Where text comes from that a request only remembers from earlier turns.
pub fn remembered() -> Vec<String> {
    facts::FACTS.origins.remembered.clone()
}
