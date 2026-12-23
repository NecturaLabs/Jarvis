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
use rustix::process::{self, Pid, kill_process};
use serde_json::{Map, Value};
use tokio::{
    signal::unix::{Signal, SignalKind, signal},
    time::{sleep, timeout},
};

use crate::{
    THREADS, hold,
    link::{Hello, Link},
    sweep,
};

/// What is made is for this user alone.
const PRIVATE: rustix::fs::Mode = rustix::fs::Mode::from_bits_truncate(0o077);
/// `LAST_S` in `hostprogram.py`: the Python server may be setting running requests aside.
const LAST: Duration = Duration::from_secs(30);
/// For one that serves nobody yet.
const LAST_AT_START: Duration = Duration::from_secs(5);
/// How long after a stop the Python server may go on. It sets requests aside for 20 s at most, and
/// systemd ends both after 90 s.
const LONGEST_STOP: Duration = Duration::from_secs(45);
/// A stop that reaches both programs may end the Python server before it is seen here.
const MOMENT: Duration = Duration::from_secs(1);
const NAME: &str = "program.jarvis-web";
/// Whose a line is, and what wrote it: only the log files say so.
const OF_FILES: [&str; 9] = [
    "request", "session", "account", "channel", "source", "process", "pid", "logger", "thread",
];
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
    if sweep::begin(site.profiles.clone(), site.logs.clone()).is_err() {
        return jarvis_program::failed("no thread to tidy up with");
    }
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
    let about = line.iter();
    let about: Vec<_> = about
        .filter(|(name, _)| !OF_FILES.contains(&name.as_str()))
        .map(|(name, value)| match value.as_str() {
            Some(text) => format!("{name}={text}"),
            None => format!("{name}={value}"),
        })
        .collect();
    let line = format!("{level} {NAME}: {said} [{}]", about.join(" "));
    // So that no second line looks like another record.
    Some(line.replace('\n', "\n  "))
}

/// What asks this program to stop.
struct Stops([Signal; 3]);

impl Stops {
    fn new() -> std::io::Result<Self> {
        Ok(Self([
            signal(SignalKind::terminate())?,
            signal(SignalKind::interrupt())?,
            signal(SignalKind::hangup())?,
        ]))
    }

    async fn next(&mut self) {
        let [term, int, hup] = &mut self.0;
        tokio::select! {
            _ = term.recv() => {}
            _ = int.recv() => {}
            _ = hup.recv() => {}
        }
    }

    /// Passes each stop on, as one may reach this program alone. The Python server sets the running
    /// requests aside, tells their pages through here and ends; this program goes on until then. One
    /// that still runs after `longest` is killed.
    async fn pass_on(mut self, pid: Pid, is_asked: &AtomicBool, longest: Duration) {
        self.next().await;
        is_asked.store(true, Ordering::Relaxed);
        let is_late = sleep(longest);
        tokio::pin!(is_late);
        loop {
            let _ = kill_process(pid, process::Signal::TERM);
            tokio::select! {
                () = self.next() => {}
                () = &mut is_late => break,
            }
        }
        let _ = kill_process(pid, process::Signal::KILL);
    }
}

/// Whether it ended because it was asked to.
async fn run(site: Site, python: &Path, words: &[String]) -> anyhow::Result<bool> {
    let mut stops = Stops::new()?;
    let hello: Hello = serde_json::from_value(site.hello).context("unreadable settings")?;
    let mut command = Command::new(python);
    command.args(["-P", "-m", "jarvis_host.webchat", "--behind"]);
    command.args(words);
    // A key at the terminal stops this program, which then tells the other.
    std::os::unix::process::CommandExt::process_group(&mut command, 0);
    let not_started = "the Python server behind it did not start";
    let (link, child) = Link::before(&mut command).map_err(|_| anyhow::Error::msg(not_started))?;
    let pid = Pid::from_child(&child);
    let begins = tokio::select! {
        () = stops.next() => None,
        begins = link.begins() => Some(begins.is_ok()),
    };
    if begins != Some(true) {
        let is_asked = begins.is_none() || timeout(MOMENT, stops.next()).await.is_ok();
        drop(link);
        let _ = kill_process(pid, process::Signal::TERM);
        tokio::task::spawn_blocking(move || end(child, LAST_AT_START)).await?;
        anyhow::ensure!(is_asked, not_started);
        return Ok(true);
    }
    let is_asked = Arc::new(AtomicBool::new(false));
    let asked = Arc::clone(&is_asked);
    let passes_on = tokio::spawn(async move { stops.pass_on(pid, &asked, LONGEST_STOP).await });
    let served = hold(hello, site.sockets, Arc::new(link), Some(&site.listening)).await;
    passes_on.abort();
    let _ = passes_on.await; // once it was waited for, its number may be another process's
    let ended = tokio::task::spawn_blocking(move || end(child, LAST)).await?;
    served?;
    Ok(is_asked.load(Ordering::Relaxed) && ended)
}

/// Waits for the Python server, whose socket is closed, and ends it when it does not. Whether it ended
/// well.
fn end(mut child: Child, longest: Duration) -> bool {
    let until = Instant::now() + longest;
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
    use std::os::unix::process::ExitStatusExt as _;

    use super::*;

    #[tokio::test]
    async fn one_that_goes_on_after_a_stop_is_killed_in_time() {
        let stops = Stops::new().unwrap();
        let mut hangs = Command::new("/bin/sh");
        hangs.args(["-c", "trap '' TERM; echo began; exec sleep 600"]);
        let mut hangs = hangs.stdout(std::process::Stdio::piped()).spawn().unwrap();
        let mut said = [0; 6];
        let out = hangs.stdout.as_mut().unwrap();
        std::io::Read::read_exact(out, &mut said).unwrap();
        let is_asked = AtomicBool::new(false);
        let pid = Pid::from_child(&hangs);
        kill_process(process::getpid(), process::Signal::HUP).unwrap();
        stops
            .pass_on(pid, &is_asked, Duration::from_millis(300))
            .await;
        assert!(is_asked.load(Ordering::Relaxed));
        let killed = process::Signal::KILL.as_raw();
        assert_eq!(hangs.wait().unwrap().signal(), Some(killed));
    }

    #[test]
    fn the_journal_has_a_line_as_python_writes_it() {
        let line = r#"{"ts":"2026-12-23T11:53:50.278Z","level":"INFO","event":"web.x","msg":"It ended","request":"0123abcd","account":"profile-1","channel":"web","pid":7,"n":2}"#;
        let expected = "INFO program.jarvis-web: It ended [event=web.x n=2]";
        assert_eq!(plain(line).as_deref(), Some(expected));
        assert_eq!(plain("no line"), None);
    }
}
