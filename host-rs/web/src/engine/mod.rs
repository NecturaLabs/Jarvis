//! The server's end of the engine, one request at a time (`engine-seam` in ADR 0073).
//!
//! Python still does this: nothing here is called yet, so its parts are built for their tests alone.

pub mod calls;
pub mod chat;
mod childlog;
mod described;
mod earlier;
mod filter;
mod lines;
pub mod model;
mod network;
mod outside;
pub mod sandbox;
mod scratch;
mod seccomp;
pub mod shut;
mod told;
mod toolbox;
pub mod tools;
pub mod transcript;
pub mod turn;
mod typed;
pub mod usrview;
