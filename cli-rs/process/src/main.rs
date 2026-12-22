//! Runs requests for a program that speaks one JSON message per line. See the README.
#![forbid(unsafe_code)]
mod host;
mod link;
mod messages;
mod request;

use link::{Incoming, Link};
use messages::VERSION;
use std::{path::PathBuf, process::ExitCode};

const USAGE: &str = "usage: jarvis-engine [--folder PATH --state PATH]

Runs Jarvis requests for another program, one JSON message per line on standard input and output.
The file and shell tools need --folder, the project they work in, and --state, a private folder.";

/// Where the tools of this process work. Without it the process runs none.
pub struct Place {
    pub folder: PathBuf,
    pub state: PathBuf,
}

fn place(mut args: impl Iterator<Item = std::ffi::OsString>) -> Result<Option<Place>, String> {
    let (mut folder, mut state) = (None, None);
    while let Some(name) = args.next() {
        let slot = match name.to_str() {
            Some("--folder") => &mut folder,
            Some("--state") => &mut state,
            _ => return Err(USAGE.into()),
        };
        *slot = Some(PathBuf::from(args.next().ok_or(USAGE)?));
    }
    match (folder, state) {
        (None, None) => Ok(None),
        (Some(folder), Some(state)) => {
            // Whoever starts the process with a folder lets it work there.
            jarvis_local::trust(&folder, &state)?;
            Ok(Some(Place { folder, state }))
        }
        _ => Err(USAGE.into()),
    }
}

fn main() -> ExitCode {
    let mut args = std::env::args_os().skip(1).peekable();
    match args.peek().and_then(|arg| arg.to_str()) {
        Some("--version") => {
            println!(
                "jarvis-engine {} (protocol {VERSION})",
                env!("CARGO_PKG_VERSION")
            );
            return ExitCode::SUCCESS;
        }
        Some("--help" | "-h") => {
            println!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        _ => {}
    }
    let place = match place(args) {
        Ok(place) => place,
        Err(text) => {
            eprintln!("{text}");
            return ExitCode::from(2);
        }
    };
    // A command of the same user must not read this line or write to it through /proc.
    #[cfg(target_os = "linux")]
    if rustix::process::set_dumpable_behavior(rustix::process::DumpableBehavior::NotDumpable)
        .is_err()
    {
        eprintln!("The process could not close itself to other programs.");
        return ExitCode::FAILURE;
    }
    let link = Link::open();
    loop {
        if let Some(Incoming::Start(start)) = link.next() {
            let request = start.request.clone();
            let done = request::run(*start, place.as_ref(), &link);
            link.finish(&request, done);
        }
        if let Some(code) = link.ended() {
            return code;
        }
    }
}
