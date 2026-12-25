//! `jarvis-web`: the front door of Jarvis Web.
//!
//! `jarvis-web serve` reads what the site needs and answers every request (`start`). Behind itself it
//! starts the Python server, for what only that one knows or does (`link::Question`).
//!
//! `jarvis-web tools` runs a request's tools for this server, in a sandbox (`toolhost`).
//!
//! `jarvis-web look` says what an uploaded file is, in a sandbox of its own (`workspace::looked`).

mod api;
mod door;
mod engine;
mod files;
mod hardware;
mod head;
mod link;
mod pages;
mod plain;
mod query;
mod quic;
mod release;
mod runs;
mod shown;
mod socket;
mod speech;
mod start;
mod store;
mod streams;
mod sweep;
mod tls;
mod told;
mod toolhost;
mod words;
mod workspace;

use std::process::ExitCode;

fn main() -> ExitCode {
    if std::env::args_os().skip(1).eq(["tools"]) {
        jarvis_program::quiet_panics("web-tools");
        return toolhost::serve();
    }
    if std::env::args_os()
        .nth(1)
        .is_some_and(|word| word == workspace::looked::WORD)
    {
        jarvis_program::quiet_panics("web-look");
        return workspace::looked::serve();
    }
    // What the tools have this program do in a process of its own.
    if let Some(done) = jarvis_toolbox::helped() {
        return done;
    }
    let (version, sources) = (env!("CARGO_PKG_VERSION"), env!("JARVIS_SOURCES"));
    if let Some(done) = jarvis_program::begin("jarvis-web", version, link::PROTOCOL, sources) {
        return done;
    }
    let words: Vec<_> = std::env::args_os().skip(1).collect();
    if let [_, python, words @ ..] = &*words {
        return start::serve(python.as_ref(), words);
    }
    // Whoever starts it by hand reads how it is started.
    jarvis_program::failed("jarvisctl webchat serve starts this program")
}
