//! What every Rust program that Python starts has in common.

pub mod build;
pub mod log;

use std::process::ExitCode;

use crate::log::{Event, Level};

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
        _ => {
            eprintln!("{name} takes no arguments but --version: Jarvis starts it, with a socket");
            Some(ExitCode::from(2))
        }
    }
}

/// The message of a panic may hold part of a request, which never goes to the log.
fn quiet_panics(name: &'static str) {
    std::panic::set_hook(Box::new(move |panic| {
        let line = Event::new(
            Level::Error,
            "program.panicked",
            "A part of the program failed",
        )
        .code("program", name);
        match panic.location() {
            Some(place) => line
                .code("file", place.file())
                .count("line", u64::from(place.line())),
            None => line,
        }
        .write();
    }));
}

#[cfg(test)]
mod tests {
    use std::process::Command;

    use super::*;

    const FAILS: &str = "JARVIS_TEST_FAILS";

    /// A child process fails here, since the hook is the whole process's.
    #[test]
    fn a_panic_says_where_and_not_what() -> std::io::Result<()> {
        if std::env::var_os(FAILS).is_some() {
            quiet_panics("a-program");
            panic!("what the user asked");
        }
        let failed = Command::new(std::env::current_exe()?)
            .args([
                "--exact",
                "tests::a_panic_says_where_and_not_what",
                "--nocapture",
            ])
            .env(FAILS, "1")
            .output()?;
        let said = [failed.stdout, failed.stderr].concat();
        let said = String::from_utf8_lossy(&said);
        assert!(
            said.contains(r#""program":"a-program","file":"program/src/lib.rs","line":"#),
            "{said}"
        );
        assert!(!said.contains("what the user asked"), "{said}");
        Ok(())
    }
}
