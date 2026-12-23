//! `jarvis-web serve <Python> <options of jarvisctl webchat serve>`: this program is first.
//!
//! It reads the settings and credentials, makes the tables, binds the address (`jarvis_serving`) and
//! starts the Python server behind it for what only that one does yet. When either ends, so does the
//! other.

use std::{
    ffi::OsString,
    io::Write as _,
    path::Path,
    process::{Child, Command, ExitCode},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use anyhow::Context as _;
use jarvis_logs::Labels;
use jarvis_program::log::write_all_to;
use jarvis_serving::{Site, Stop, options::Options};
use rustix::process::{Pid, Signal, kill_process};
use serde_json::{Map, Value};
use tokio::signal::unix::{SignalKind, signal};

use crate::{
    THREADS, hold,
    link::{Hello, Link},
};

/// What is made is for this user alone.
const PRIVATE: rustix::fs::Mode = rustix::fs::Mode::from_bits_truncate(0o077);
/// `LAST_S` in `hostprogram.py`: the Python server may be setting running requests aside.
const LAST: Duration = Duration::from_secs(30);
const NAME: &str = "program.jarvis-web";
const AGAIN: Duration = Duration::from_millis(20);

/// Serves until the Python server ends, or says why not.
pub fn serve(python: &Path, words: &[OsString]) -> ExitCode {
    // Before anything is made: what the Python server starts later has it from here.
    rustix::process::umask(PRIVATE);
    let words: Option<Vec<String>> = words
        .iter()
        .map(|word| word.to_str().map(str::to_owned))
        .collect();
    let words = words.unwrap_or_else(|| vec![String::new()]); // which is no option
    let opened = Options::read(&words).and_then(|options| jarvis_serving::open(&options, python));
    let site = match opened {
        Ok(site) => site,
        Err(Stop { said, code }) => {
            tell(&said);
            return ExitCode::from(code);
        }
    };
    let logs = site.logs.place(Labels::default());
    write_all_to(Arc::new(move |line| {
        logs(line);
        // As Python's lines are in the journal, for who looks there.
        if let Some(line) = plain(line) {
            tell(&line);
        }
    }));
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(THREADS)
        .enable_all()
        .build();
    let served = runtime
        .context("could not start")
        .and_then(|runtime| runtime.block_on(run(site, python, &words)));
    match served {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => jarvis_program::failed("the Python server behind it ended"),
        Err(error) => {
            let why = error.downcast_ref::<&'static str>();
            jarvis_program::failed(why.copied().unwrap_or("something unexpected"))
        }
    }
}

/// Says a line on the standard error. One that nobody can take is lost, and nothing else.
fn tell(line: &str) {
    let _ = writeln!(std::io::stderr(), "{line}");
}

/// A line of the log as the journal has it (`PlainFormatter` in `jarvis/logline.py`).
fn plain(line: &str) -> Option<String> {
    let mut line: Map<String, Value> = serde_json::from_str(line).ok()?;
    let mut taken = |name: &str| Some(line.shift_remove(name)?.as_str()?.to_owned());
    let (_, level, said) = (taken("ts"), taken("level")?, taken("msg")?);
    let about: Vec<_> = line
        .iter()
        .map(|(name, value)| match value.as_str() {
            Some(text) => format!("{name}={text}"),
            None => format!("{name}={value}"),
        })
        .collect();
    Some(format!("{level} {NAME}: {said} [{}]", about.join(" ")))
}

/// Whether it ended because it was asked to.
async fn run(site: Site, python: &Path, words: &[String]) -> anyhow::Result<bool> {
    let mut stops = [
        signal(SignalKind::terminate())?,
        signal(SignalKind::interrupt())?,
        signal(SignalKind::hangup())?,
    ];
    let hello: Hello = serde_json::from_value(site.hello).context("unreadable settings")?;
    let mut command = Command::new(python);
    command.args(["-P", "-m", "jarvis_host.webchat", "--behind"]);
    command.args(words);
    // A key at the terminal stops this program, which then tells the other.
    std::os::unix::process::CommandExt::process_group(&mut command, 0);
    let (link, child) = Link::before(&mut command)
        .await
        .map_err(|_| anyhow::Error::msg("the Python server behind it did not start"))?;
    let is_asked = Arc::new(AtomicBool::new(false));
    let pid = Pid::from_child(&child);
    let asked = Arc::clone(&is_asked);
    // A stop may reach this program alone. The Python server sets the running requests aside, tells
    // their pages through here and ends; this program goes on until then.
    let passes_on = tokio::spawn(async move {
        let [term, int, hup] = &mut stops;
        loop {
            tokio::select! {
                _ = term.recv() => {}
                _ = int.recv() => {}
                _ = hup.recv() => {}
            }
            asked.store(true, Ordering::Relaxed);
            let _ = kill_process(pid, Signal::TERM);
        }
    });
    let mut out = std::io::stdout();
    let _ = writeln!(out, "{}", site.listening).and_then(|()| out.flush());
    let served = hold(hello, site.sockets, Arc::new(link), false).await;
    passes_on.abort(); // once it was waited for, its number may be another process's
    let ended = tokio::task::spawn_blocking(move || end(child)).await?;
    served?;
    Ok(is_asked.load(Ordering::Relaxed) && ended)
}

/// Waits for the Python server, whose socket is closed, and ends it when it does not. Whether it ended
/// well.
fn end(mut child: Child) -> bool {
    let until = Instant::now() + LAST;
    while Instant::now() < until {
        match child.try_wait() {
            Ok(None) => std::thread::sleep(AGAIN),
            Ok(Some(status)) => return status.success(),
            Err(_) => return false,
        }
    }
    let _ = child.kill();
    let _ = child.wait();
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_journal_has_a_line_as_python_writes_it() {
        let line = r#"{"ts":"2026-12-23T11:53:50.278Z","level":"INFO","event":"web.x","msg":"It ended","n":2}"#;
        let expected = "INFO program.jarvis-web: It ended [event=web.x n=2]";
        assert_eq!(plain(line).as_deref(), Some(expected));
        assert_eq!(plain("no line"), None);
    }
}
