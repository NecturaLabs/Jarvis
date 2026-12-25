//! `jarvis-web serve` for a test that stands in for the Python server (`tests/front_server.py`).
//!
//! The modules of `jarvis-web` are built into this program as they are, and it is started as that one
//! is. Two things are a test's own: `JARVIS_BEHIND` names what is started in the place of the Python
//! server, and the JSON in `JARVIS_APART` changes what the site knows, such as where it signs people
//! in.
#![allow(
    dead_code,
    unfulfilled_lint_expectations,
    reason = "the program itself has more to do"
)]

#[path = "../src/api/mod.rs"]
mod api;
#[path = "../src/door.rs"]
mod door;
#[path = "../src/engine/mod.rs"]
mod engine;
#[path = "../src/files.rs"]
mod files;
#[path = "../src/hardware.rs"]
mod hardware;
#[path = "../src/head.rs"]
mod head;
#[path = "../src/link.rs"]
mod link;
#[path = "../src/pages/mod.rs"]
mod pages;
#[path = "../src/plain.rs"]
mod plain;
#[path = "../src/query.rs"]
mod query;
#[path = "../src/quic.rs"]
mod quic;
#[path = "../src/release/mod.rs"]
mod release;
#[path = "../src/runs/mod.rs"]
mod runs;
#[path = "../src/shown.rs"]
mod shown;
#[path = "../src/socket.rs"]
mod socket;
#[path = "../src/speech/mod.rs"]
mod speech;
#[path = "../src/start.rs"]
mod start;
#[path = "../src/store/mod.rs"]
mod store;
#[path = "../src/streams.rs"]
mod streams;
#[path = "../src/sweep.rs"]
mod sweep;
#[path = "../src/tls.rs"]
mod tls;
#[path = "../src/told.rs"]
mod told;
#[path = "../src/words.rs"]
mod words;
#[path = "../src/workspace/mod.rs"]
mod workspace;

use std::{env, path::Path, process::ExitCode};

use serde_json::Value;

/// Puts what a test says in the place of what is there, field by field.
fn change(known: &mut Value, by: Value) {
    match (known, by) {
        (Value::Object(known), Value::Object(by)) => {
            for (name, value) in by {
                change(known.entry(name).or_insert(Value::Null), value);
            }
        }
        (known, by) => *known = by,
    }
}

fn main() -> anyhow::Result<ExitCode> {
    if std::env::args_os()
        .nth(1)
        .is_some_and(|word| word == workspace::looked::WORD)
    {
        return Ok(workspace::looked::serve());
    }
    let words: Vec<_> = env::args_os().skip(1).collect();
    let (Some((python, words)), Some(behind)) = (words.split_first(), env::var_os("JARVIS_BEHIND"))
    else {
        anyhow::bail!("tests/front_server.py starts this");
    };
    let by = serde_json::from_str(&env::var("JARVIS_APART")?)?;
    let (python, behind) = (Path::new(python), Path::new(&behind));
    Ok(start::serve_with(python, words, behind, |known| {
        change(known, by)
    }))
}
