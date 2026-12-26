//! Runs requests for a program that speaks one JSON message per line. See the README.
#![forbid(unsafe_code)]
mod host;
mod link;
mod log;
pub mod memory;
pub mod messages;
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

/// Why the process does not start: `why` for the log, and `text` for whoever starts it, since that
/// may name a file.
struct Refused {
    why: &'static str,
    text: String,
}

impl Refused {
    #[cfg(target_os = "linux")]
    fn new(why: &'static str) -> impl Fn(std::io::Error) -> Self {
        move |error| Self {
            why,
            text: error.to_string(),
        }
    }
    fn usage() -> Self {
        Self {
            why: "wrong arguments",
            text: USAGE.into(),
        }
    }
}

fn place(mut args: impl Iterator<Item = std::ffi::OsString>) -> Result<Option<Place>, Refused> {
    let (mut folder, mut state, mut commands) = (None, None, None);
    while let Some(name) = args.next() {
        let slot = match name.to_str() {
            Some("--folder") => &mut folder,
            Some("--state") => &mut state,
            Some("--commands") if cfg!(target_os = "linux") => &mut commands,
            _ => return Err(Refused::usage()),
        };
        *slot = Some(PathBuf::from(args.next().ok_or_else(Refused::usage)?));
    }
    let (folder, state) = match (folder, state) {
        (Some(folder), Some(state)) => (folder, state),
        (None, None) if commands.is_none() => return Ok(None),
        _ => return Err(Refused::usage()),
    };
    // Before the sandbox is tried, so not even the trial is started by a program others can open.
    close(commands.is_none())?;
    Ok(Some(Place {
        #[cfg(target_os = "linux")]
        confinement: commands
            .map(|file| Confinement::load(&file, &folder, &state))
            .transpose()
            .map_err(Refused::new("the sandbox for commands cannot be used"))?
            .map(Into::into),
        folder,
        state,
    }))
}

/// Keep other programs of the same user away from this line, which /proc would let them open.
/// A command in a process list of its own never sees this program there.
#[cfg(target_os = "linux")]
fn close(beside_commands: bool) -> Result<(), Refused> {
    use rustix::process::{DumpableBehavior, dumpable_behavior, set_dumpable_behavior};
    let failed = |error: rustix::io::Errno| {
        Refused::new("the process cannot be closed to other programs")(error.into())
    };
    let open = dumpable_behavior().map_err(failed)? == DumpableBehavior::Dumpable;
    if open && beside_commands {
        // A command left over from before can be quicker than anything done here. Linux closes a
        // program from its first moment if the user who runs it cannot read its file.
        return Err(Refused {
            why: "the user who runs this program can read its file",
            text: "Install this program so that the user who runs it cannot read the file (mode 0711, another owner). Otherwise their other programs could write to its line.".into(),
        });
    }
    set_dumpable_behavior(DumpableBehavior::NotDumpable).map_err(failed)
}
#[cfg(not(target_os = "linux"))]
fn close(_beside_commands: bool) -> Result<(), Refused> {
    Ok(())
}

/// Without a folder nothing is started here, so no program may ever gain rights through this one.
#[cfg(target_os = "linux")]
fn gain_nothing() -> Result<(), Refused> {
    rustix::thread::set_no_new_privs(true)
        .map_err(|error| Refused::new("the process cannot give up gaining rights")(error.into()))
}
#[cfg(not(target_os = "linux"))]
fn gain_nothing() -> Result<(), Refused> {
    Ok(())
}

/// Not for anyone to call: a command with a network starts through this, inside its sandbox.
#[cfg(target_os = "linux")]
fn bridge(args: Vec<std::ffi::OsString>) -> ExitCode {
    let number = |text: &std::ffi::OsString| text.to_str()?.parse().ok();
    let (door, key, served, command) = match args.as_slice() {
        [door, key, dashes, command @ ..] if dashes == "--" => (door, key, None, command),
        [door, key, open, port, dashes, command @ ..] if dashes == "--" => {
            let port = number(port).and_then(|port| u16::try_from(port).ok());
            let Some(served) = number(open).zip(port) else {
                return ExitCode::from(2);
            };
            (door, key, Some(served), command)
        }
        _ => return ExitCode::from(2),
    };
    match confined::bridge(door.as_ref(), key.as_ref(), served, command) {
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
    // From here on the standard error is a log that another program reads.
    jarvis_log::quiet_panics("jarvis-engine");
    let place = match place(args).and_then(|place| {
        close(false)?;
        if place.is_none() {
            gain_nothing()?;
        }
        if let Some(Place { folder, state, .. }) = &place {
            // Whoever starts the process with a folder lets it work there.
            jarvis_local::trust(folder, state).map_err(|text| Refused {
                why: "the folder cannot be used",
                text,
            })?;
        }
        Ok(place)
    }) {
        Ok(place) => place,
        Err(Refused { why, text }) => {
            let _ = jarvis_log::failed(why);
            eprintln!("{text}");
            return ExitCode::from(2);
        }
    };
    let link = Link::open();
    if place.is_some() {
        let link = link.clone();
        std::thread::spawn(move || link.watch());
    }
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
            link.tasks.close();
            return code;
        }
    }
}
