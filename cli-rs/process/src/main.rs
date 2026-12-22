//! Runs requests for a program that speaks one JSON message per line. See the README.
#![forbid(unsafe_code)]
mod host;
mod link;
mod log;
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
fn close(runs_commands: bool) -> Result<(), &'static str> {
    use rustix::process::{DumpableBehavior, dumpable_behavior, set_dumpable_behavior};
    let failed = |_| "the process cannot be closed to other programs";
    let open = dumpable_behavior().map_err(failed)? == DumpableBehavior::Dumpable;
    if open && runs_commands {
        // A command left over from before can be quicker than anything done here. Linux closes a
        // program from its first moment if the user who runs it cannot read its file.
        return Err("the user who runs this program can read its file");
    }
    set_dumpable_behavior(DumpableBehavior::NotDumpable).map_err(failed)
}
#[cfg(not(target_os = "linux"))]
fn close(_runs_commands: bool) -> Result<(), &'static str> {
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
    let place = match place(args) {
        Ok(place) => place,
        Err(usage) => {
            eprintln!("{usage}");
            return ExitCode::from(2);
        }
    };
    // From here on the standard error is a log that another program reads.
    jarvis_log::quiet_panics("jarvis-engine");
    if let Err(why) = close(place.is_some()).and_then(|()| match &place {
        // Whoever starts the process with a folder lets it work there.
        Some(Place { folder, state }) => jarvis_local::trust(folder, state)
            .map(drop)
            .map_err(|_| "the folder cannot be used"),
        None => Ok(()),
    }) {
        let _ = jarvis_log::failed(why);
        return ExitCode::from(2);
    }
    let link = Link::open();
    #[cfg(unix)]
    match Signals::new([SIGTERM, SIGINT, SIGHUP]) {
        Ok(mut signals) => {
            let link = link.clone();
            std::thread::spawn(move || signals.forever().for_each(|_| link.end()));
        }
        Err(_) => {
            return jarvis_log::failed("it could not end its commands when it is stopped");
        }
    }
    loop {
        if let Some(Incoming::Start(start)) = link.next() {
            let request = start.request.clone();
            link.log.begin(start.log_request.as_deref());
            let done = request::run(*start, place.as_ref(), &link);
            link.log.end(&done);
            link.finish(&request, done);
        }
        if let Some(code) = link.ended() {
            return code;
        }
    }
}
