//! The server's end of the engine, one request at a time (`engine-seam` in ADR 0073).
//!
//! Python still does this. Only the look-ups of the terminal client call something here: who judges what
//! leaves, and how the model is asked.

pub mod chat;
mod childlog;
mod described;
pub mod filter;
mod lines;
pub mod meter;
mod network;
mod outside;
pub mod rooms;
pub mod sandbox;
pub mod scratch;
mod seccomp;
pub mod shut;
mod told;
pub mod toolbox;
pub mod tools;
pub mod turn;
pub mod usrview;

pub use jarvis_model::{calls, client as model};
pub use jarvis_records::transcript;
use jarvis_records::typed;
