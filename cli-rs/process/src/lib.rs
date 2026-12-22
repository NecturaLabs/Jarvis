//! Runs requests for a program that speaks one JSON message per line. See the README.
#![forbid(unsafe_code)]
mod host;
mod link;
mod messages;
mod request;

#[cfg(target_os = "linux")]
use jarvis_local::confined::{self, Confinement};
use link::{Incoming, Link};
use messages::VERSION;
#[cfg(unix)]
use signal_hook::{
    consts::{SIGHUP, SIGINT, SIGTERM},
    iterator::Signals,
};
use std::{path::PathBuf, process::ExitCode};

const USAGE: &str = "usage: jarvis-engine [--folder PATH --state PATH [--commands FILE]]

Runs Jarvis requests for another program, one JSON message per line on standard input and output.
The file and shell tools need --folder, the project they work in, and --state, a private folder.
With --commands every command runs in a sandbox of its own, as FILE says (Linux only).";

/// Where the tools of this process work. Without it the process runs none.
pub struct Place {
    pub folder: PathBuf,
    pub state: PathBuf,
    /// How a command starts in a process list of its own.
    #[cfg(target_os = "linux")]
    pub confinement: Option<std::sync::Arc<Confinement>>,
}

fn place(mut args: impl Iterator<Item = std::ffi::OsString>) -> Result<Option<Place>, String> {
    let (mut folder, mut state, mut commands) = (None, None, None);
    while let Some(name) = args.next() {
        let slot = match name.to_str() {
            Some("--folder") => &mut folder,
            Some("--state") => &mut state,
            Some("--commands") if cfg!(target_os = "linux") => &mut commands,
            _ => return Err(USAGE.into()),
        };
        *slot = Some(PathBuf::from(args.next().ok_or(USAGE)?));
    }
    let (folder, state) = match (folder, state) {
        (Some(folder), Some(state)) => (folder, state),
        (None, None) if commands.is_none() => return Ok(None),
        _ => return Err(USAGE.into()),
    };
    // Before the sandbox is tried, so not even the trial is started by a program others can open.
    close(commands.is_none())?;
    Ok(Some(Place {
        #[cfg(target_os = "linux")]
        confinement: commands
            .map(|file| Confinement::load(&file, &folder, &state))
            .transpose()
            .map_err(|error| error.to_string())?
            .map(Into::into),
        folder,
        state,
    }))
}

/// Keep other programs of the same user away from this line, which /proc would let them open.
/// A command in a process list of its own never sees this program there.
#[cfg(target_os = "linux")]
fn close(beside_commands: bool) -> Result<(), String> {
    use rustix::process::{DumpableBehavior, dumpable_behavior, set_dumpable_behavior};
    let open =
        dumpable_behavior().map_err(|error| error.to_string())? == DumpableBehavior::Dumpable;
    if open && beside_commands {
        // A command left over from before can be quicker than anything done here. Linux closes a
        // program from its first moment if the user who runs it cannot read its file.
        return Err("Install this program so that the user who runs it cannot read the file (mode 0711, another owner). Otherwise their other programs could write to its line.".into());
    }
    set_dumpable_behavior(DumpableBehavior::NotDumpable).map_err(|error| error.to_string())
}
#[cfg(not(target_os = "linux"))]
fn close(_beside_commands: bool) -> Result<(), String> {
    Ok(())
}

/// Not for anyone to call: a command with a network starts through this, inside its sandbox.
#[cfg(target_os = "linux")]
fn bridge(args: Vec<std::ffi::OsString>) -> ExitCode {
    let [door, key, dashes, command @ ..] = args.as_slice() else {
        return ExitCode::from(2);
    };
    if dashes != "--" {
        return ExitCode::from(2);
    }
    match confined::bridge(door.as_ref(), key.as_ref(), command) {
        Ok(code) => ExitCode::from(u8::try_from(code).unwrap_or(1)),
        Err(error) => {
            eprintln!(
                "{}: {error}",
                command
                    .first()
                    .map_or("".into(), |name| name.to_string_lossy())
            );
            ExitCode::from(127)
        }
    }
}

/// The whole program. `sources` names what it was built from, for the program that starts it to tell
/// an old build (`host-rs/engine`).
pub fn run(sources: &str) -> ExitCode {
    let mut args = std::env::args_os().skip(1).peekable();
    match args.peek().and_then(|arg| arg.to_str()) {
        Some("--version") => {
            let sources = if sources.is_empty() {
                String::new()
            } else {
                format!(" sources {sources}")
            };
            println!(
                "jarvis-engine {} protocol {VERSION}{sources}",
                env!("CARGO_PKG_VERSION")
            );
            return ExitCode::SUCCESS;
        }
        Some("--help" | "-h") => {
            println!("{USAGE}");
            return ExitCode::SUCCESS;
        }
        #[cfg(target_os = "linux")]
        Some("--bridge") => return bridge(args.skip(1).collect()),
        _ => {}
    }
    let place = match place(args).and_then(|place| {
        close(false)?;
        if let Some(Place { folder, state, .. }) = &place {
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
