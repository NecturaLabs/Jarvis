//! The server's end of the engine, one request at a time (`engine-seam` in ADR 0073).
//!
//! Python still does this: nothing here is called yet, so its parts are built for their tests alone.

mod calls;
mod chat;
mod childlog;
mod described;
mod earlier;
mod filter;
mod lines;
mod model;
mod network;
mod outside;
mod sandbox;
mod scratch;
mod seccomp;
mod shut;
mod told;
mod toolbox;
mod tools;
mod transcript;
mod typed;
mod usrview;
