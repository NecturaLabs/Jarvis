//! `jarvis-web serve <Python> <options of jarvisctl webchat serve>`: this program is first.
//!
//! It reads the settings and credentials, makes the tables, binds the address (`jarvis_serving`) and
//! starts the Python server behind it for what only that one does yet. When either ends, so does the
//! other.

use std::{
    ffi::OsString,
    io::Write as _,
    os::fd::OwnedFd,
    path::Path,
    process::{Child, Command, ExitCode},
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::Context as _;
use jarvis_logs::Labels;
use jarvis_program::log::{Event, Level, write_all_to};
use jarvis_serving::{Site, options::Options};
use rustix::process::{self, Pid, kill_process};
use serde_json::{Map, Value};
use tokio::{
    signal::unix::{SignalKind, signal},
    sync::watch,
    time::timeout,
};

use crate::{
    door::Door,
    link::{Hello, Link},
    sweep, tls, told,
};

const THREADS: usize = 4;
/// How long the replies under way get to reach their readers once the Python server is gone.
const LAST_REPLIES: Duration = Duration::from_secs(2);
/// What is made is for this user alone.
const PRIVATE: rustix::fs::Mode = rustix::fs::Mode::from_bits_truncate(0o077);
/// For the Python server to end once its socket is closed. Requests are set aside by then, for which
/// they get 20 s, and systemd ends both after 90 s.
const LAST: Duration = Duration::from_secs(30);
/// For one that serves nobody yet.
const LAST_AT_START: Duration = Duration::from_secs(5);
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
    serve_with(python, words, python, |_| ())
}

/// As `serve`, with `behind` in the place of the Python server and a change of what the site knows.
/// The tests have both of their own (`examples/apart.rs`).
pub fn serve_with(
    python: &Path,
    words: &[OsString],
    behind: &Path,
    change: impl FnOnce(&mut Value),
) -> ExitCode {
    // Before anything is made: what the Python server starts later has it from here.
    rustix::process::umask(PRIVATE);
    let words: Option<Vec<String>> = words
        .iter()
        .map(|word| word.to_str().map(str::to_owned))
        .collect();
    let words = words.unwrap_or_else(|| vec![String::new()]); // which is no option
    let opened = Options::read(&words).and_then(|options| jarvis_serving::open(&options, python));
    let mut site = match opened {
        Ok(site) => site,
        Err(jarvis_serving::Stop { said, code }) => {
            tell(&said);
            return ExitCode::from(code);
        }
    };
    change(&mut site.hello);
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
    // The site is served all the same, and says that it is under maintenance.
    if let Some((program, why)) = site.answers_nobody() {
        let words = "Jarvis Web answers nobody: this program cannot be used";
        Event::new(Level::Error, "program.refused", words)
            .code("program", program)
            .code("why", why.word())
            .write();
    }
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(THREADS)
        .enable_all()
        .build();
    let served = runtime
        .context("could not start")
        .and_then(|runtime| runtime.block_on(run(site, behind, &words)));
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

/// Whether this program was asked to stop: systemd ends it so, or a key at the terminal.
struct Stop(watch::Receiver<bool>);

impl Stop {
    fn begin() -> std::io::Result<Self> {
        let mut term = signal(SignalKind::terminate())?;
        let mut int = signal(SignalKind::interrupt())?;
        let mut hup = signal(SignalKind::hangup())?;
        let (asks, asked) = watch::channel(false);
        tokio::spawn(async move {
            tokio::select! {
                _ = term.recv() => {}
                _ = int.recv() => {}
                _ = hup.recv() => {}
            }
            asks.send_replace(true);
            asks.closed().await; // the next ones do nothing: it stops already
        });
        Ok(Self(asked))
    }

    async fn asked(&self) {
        let _ = self.0.clone().wait_for(|is_asked| *is_asked).await;
    }

    /// Whether it was asked, for what ended by itself: a stop that reaches both programs may end the
    /// Python server first.
    async fn was_asked(&self) -> bool {
        timeout(MOMENT, self.asked()).await.is_ok()
    }
}

/// Whether it ended because it was asked to.
async fn run(site: Site, python: &Path, words: &[String]) -> anyhow::Result<bool> {
    let stop = Stop::begin()?;
    let hello: Hello = serde_json::from_value(site.hello).context("unreadable settings")?;
    let mut command = Command::new(python);
    command.args(["-P", "-m", "jarvis_host.webchat"]);
    command.args(words);
    // A key at the terminal stops this program, which then ends the other.
    std::os::unix::process::CommandExt::process_group(&mut command, 0);
    let not_started = "the Python server behind it did not start";
    let (link, child) = Link::before(&mut command).map_err(|_| anyhow::Error::msg(not_started))?;
    let begins = tokio::select! {
        () = stop.asked() => false,
        begins = link.begins() => begins.is_ok(),
    };
    if !begins {
        let is_asked = stop.was_asked().await;
        drop(link);
        let _ = kill_process(Pid::from_child(&child), process::Signal::TERM);
        tokio::task::spawn_blocking(move || end(child, LAST_AT_START)).await?;
        anyhow::ensure!(is_asked, not_started);
        return Ok(true);
    }
    let served = hold(
        hello,
        site.sockets,
        Arc::new(link),
        &site.listening,
        stop.asked(),
    )
    .await;
    let ended = tokio::task::spawn_blocking(move || end(child, LAST)).await?;
    served?;
    Ok(stop.was_asked().await && ended)
}

/// Holds the address until the Python server at the other end of `link` is gone, or `stop` asks for the
/// end: then the running requests are set aside first. Once it serves, it says `listening`.
async fn hold(
    hello: Hello,
    mut sockets: Vec<OwnedFd>,
    link: Arc<Link>,
    listening: &str,
    stop: impl Future<Output = ()>,
) -> anyhow::Result<()> {
    anyhow::ensure!(!sockets.is_empty(), "no address to serve");
    let listener = std::net::TcpListener::from(sockets.remove(0));
    listener.set_nonblocking(true)?;
    let listener = tokio::net::TcpListener::from_std(listener)?;
    let tls = hello.tls.as_ref().map(tls::Tls::load).transpose()?;
    let connections = hello.connections;
    let log_level = hello.log_level.clone();
    let door = Arc::new(Door::new(hello, Arc::clone(&link))?);
    let quic = match (&tls, sockets.pop()) {
        (Some(tls), Some(socket)) => Some(tls.quic(socket.into())?),
        _ => None,
    };
    let requests = door.requests_of_accounts();
    // Before anyone may send: what waits longest goes on first.
    let cut = requests.reserve().await;
    let mut out = std::io::stdout();
    let _ = writeln!(out, "{listening}").and_then(|()| out.flush());
    jarvis_program::ready(env!("CARGO_PKG_VERSION"), &log_level);
    let tcp = match tls {
        Some(tls) => tokio::spawn(tls::accept(listener, tls, Arc::clone(&door))),
        None => tokio::spawn(crate::plain::accept(
            listener,
            connections,
            Arc::clone(&door),
        )),
    };
    let udp = quic.map(|endpoint| tokio::spawn(tls::accept_quic(endpoint, Arc::clone(&door))));
    tokio::spawn(Arc::clone(&requests).resume(cut));
    let ends = async {
        stop.await;
        let began = Instant::now();
        // What the requests need of the Python server still comes meanwhile.
        let cut = requests.drain().await;
        Event::new(Level::Info, "program.stopped", "The web server stopped")
            .count("cut_runs", cut as u64)
            .took(began.elapsed())
            .write();
        link.close();
        std::future::pending().await // `listen` hears of it
    };
    tokio::select! {
        () = ends => {}
        () = link.listen(|asked| {
            tokio::spawn(Arc::clone(&requests).tell(asked));
        }) => {}
    }
    tcp.abort();
    if let Some(udp) = udp {
        udp.abort();
    }
    door.finish(LAST_REPLIES).await;
    told::rest(true);
    Ok(())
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
    use super::*;

    #[test]
    fn one_that_does_not_end_is_killed_in_time() {
        let mut hangs = Command::new("/bin/sh");
        hangs.args(["-c", "trap '' TERM; exec sleep 600"]);
        let hangs = hangs.spawn().unwrap();
        let pid = Pid::from_child(&hangs);
        assert!(!end(hangs, Duration::from_millis(100)));
        assert!(process::test_kill_process(pid).is_err());
        let ends = Command::new("/bin/true").spawn().unwrap();
        assert!(end(ends, LAST));
    }

    #[test]
    fn the_journal_has_a_line_as_python_writes_it() {
        let line = r#"{"ts":"2026-12-23T11:53:50.278Z","level":"INFO","event":"web.x","msg":"It ended","request":"0123abcd","account":"profile-1","channel":"web","pid":7,"n":2}"#;
        let expected = "INFO program.jarvis-web: It ended [event=web.x n=2]";
        assert_eq!(plain(line).as_deref(), Some(expected));
        assert_eq!(plain("no line"), None);
    }
}
