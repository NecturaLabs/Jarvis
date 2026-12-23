//! What every Rust program that Python starts has in common.

pub mod address;
pub mod build;
pub mod pyjson;
pub mod python;
pub mod raw;
pub mod request;
pub mod words;

use std::process::ExitCode;

pub use jarvis_log::{self as log, failed, quiet_panics, ready};

/// Begins a program: answers `--version`, or has every panic say only where it was. Returns the exit
/// code when that is all there was to do.
///
/// Python reads the version line in `jarvis_host/hostprogram.py`, and uses a program from its own
/// checkout only when `sources` is what the checkout has now.
pub fn begin(name: &'static str, version: &str, protocol: u32, sources: &str) -> Option<ExitCode> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    match args.as_slice() {
        [] => {
            quiet_panics(name);
            None
        }
        [only] if only == "--version" => {
            println!("{name} {version} protocol {protocol} sources {sources}");
            Some(ExitCode::SUCCESS)
        }
        [first, ..] if first == "serve" && name == "jarvis-web" => {
            quiet_panics(name);
            None
        }
        _ => {
            eprintln!("{name} takes no arguments but --version: Jarvis starts it, with a socket");
            Some(ExitCode::from(2))
        }
    }
}
