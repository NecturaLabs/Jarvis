//! The server's end of the engine, one request at a time (`engine-seam` in ADR 0073).
//!
//! Python still does this: nothing here is called yet, so its parts are built for their tests alone.

mod chat;
mod lines;
mod told;
