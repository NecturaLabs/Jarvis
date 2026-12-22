//! Runs requests for a program that speaks one JSON message per line. See the README.
#![forbid(unsafe_code)]
mod host;
mod link;
mod messages;
mod request;

use link::{Incoming, Link};
use messages::VERSION;
#[cfg(unix)]
use signal_hook::{
    consts::{SIGHUP, SIGINT, SIGTERM},
    iterator::Signals,
};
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
        (Some(folder), Some(state)) => Ok(Some(Place { folder, state })),
        _ => Err(USAGE.into()),
    }
}

/// Keep other programs of the same user away from this line, which /proc would let them open.
#[cfg(target_os = "linux")]
fn close(runs_commands: bool) -> Result<(), String> {
    use rustix::process::{DumpableBehavior, dumpable_behavior, set_dumpable_behavior};
    let open =
        dumpable_behavior().map_err(|error| error.to_string())? == DumpableBehavior::Dumpable;
    if open && runs_commands {
        // A command left over from before can be quicker than anything done here. Linux closes a
        // program from its first moment if the user who runs it cannot read its file.
        return Err("Install this program so that the user who runs it cannot read the file (mode 0711, another owner). Otherwise their other programs could write to its line.".into());
    }
    set_dumpable_behavior(DumpableBehavior::NotDumpable).map_err(|error| error.to_string())
}
#[cfg(not(target_os = "linux"))]
fn close(_runs_commands: bool) -> Result<(), String> {
    Ok(())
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
    let place = match place(args).and_then(|place| {
        close(place.is_some())?;
        if let Some(Place { folder, state }) = &place {
            // Whoever starts the process with a folder lets it work there.
            jarvis_local::trust(folder, state)?;
        }
        Ok(place)
    }) {
        Ok(place) => place,
        Err(text) => {
            eprintln!("{text}");
            return ExitCode::from(2);
        }
    };
    let link = Link::open();
    #[cfg(unix)]
    match Signals::new([SIGTERM, SIGINT, SIGHUP]) {
        Ok(mut signals) => {
            let link = link.clone();
            std::thread::spawn(move || signals.forever().for_each(|_| link.end()));
        }
        Err(error) => {
            eprintln!("The process cannot end its commands when it is stopped: {error}");
            return ExitCode::FAILURE;
        }
    }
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
