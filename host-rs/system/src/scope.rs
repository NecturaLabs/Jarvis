//! Runs a program in a systemd user scope of its own, for a limited time, and ends everything it
//! started with it.
//!
//! The program is named by the caller's code, never by a model. What it may do is up to the caller:
//! the scope caps its memory, tasks and time, and makes sure that nothing of it is left.

use std::{
    any::Any,
    collections::BTreeSet,
    ffi::OsString,
    fs::{self, File},
    io::{self, Read},
    net::SocketAddr,
    os::{fd::OwnedFd, unix::process::ExitStatusExt as _},
    pin::Pin,
    process::{Child, Command, ExitStatus, Stdio},
    sync::{
        Arc, Mutex, PoisonError,
        atomic::{AtomicBool, AtomicU32, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant},
};

use command_fds::CommandFdExt as _;
use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    process::{Pid, PidfdFlags, pidfd_open},
};
use tokio::sync::oneshot;

use crate::{clock::Until, listen};

pub const SYSTEMD_RUN: &str = "/usr/bin/systemd-run";
const SETPRIV: &str = "/usr/bin/setpriv";
const SYSTEMCTL: &str = "/usr/bin/systemctl";
const PATH: &str = "/usr/local/bin:/usr/bin";
/// For the user manager to end a scope, and to answer each question about it.
const END: Duration = Duration::from_secs(10);
/// How often a running program checks whether it was stopped.
const CHECK: Duration = Duration::from_millis(250);

pub type Later<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Says that work is not wanted any more. All copies share it.
#[derive(Clone, Default)]
pub struct Stop(Arc<AtomicBool>);

impl Stop {
    pub fn set(&self) {
        self.0.store(true, Ordering::Release);
    }

    pub fn is_set(&self) -> bool {
        self.0.load(Ordering::Acquire)
    }
}

/// Stops what a call started when the call is given up.
pub struct Leash(pub Stop);

impl Leash {
    /// Lets go: what was started goes on.
    pub fn off(mut self) {
        self.0 = Stop::default();
    }
}

impl Drop for Leash {
    fn drop(&mut self) {
        self.0.set();
    }
}

/// What is known of a program while it runs. All copies share it.
#[derive(Clone, Default)]
pub struct Live(Arc<Seen>);

#[derive(Default)]
struct Seen {
    pid: AtomicU32,
    output: Mutex<Vec<u8>>,
}

impl Live {
    /// Zero until it was started.
    pub fn pid(&self) -> u32 {
        self.0.pid.load(Ordering::Acquire)
    }

    /// What it said so far, as far as it is kept.
    pub fn output(&self) -> String {
        let kept = self.0.output.lock().unwrap_or_else(PoisonError::into_inner);
        String::from_utf8_lossy(&kept).into_owned()
    }
}

/// One program to run. The command line starts with [`SYSTEMD_RUN`] and names `unit` as its scope.
pub struct Job {
    pub command: Vec<OsString>,
    pub unit: String,
    pub limit: Duration,
    /// When nobody waits for it any more, it is not started. Without it, that is no matter.
    pub until: Option<Until>,
    /// How much of its output and errors is kept, from the start.
    pub keep: usize,
    /// Its standard input: nothing, or a file that it reads without knowing the path.
    pub input: Option<File>,
    /// Open files that it is given under their own numbers, which its command line names. It gets no
    /// other but its input and its output.
    pub given: Vec<OwnedFd>,
    /// For whoever looks at it while it runs.
    pub live: Live,
    /// Kept until nothing of the program is left, also when nobody waits for it any more: the folder
    /// it writes to, or a turn that the next one waits for.
    pub holds: Box<dyn Any + Send>,
}

#[derive(Debug, PartialEq, Eq)]
pub struct Ran {
    /// How it ended: none when its time ran out, and below zero for the signal that killed it.
    pub status: Option<i32>,
    pub output: String,
    /// Whether the scope was seen to be gone. If not, something the program started may still run.
    pub ended: bool,
}

#[derive(Debug)]
pub enum Trouble {
    /// It was stopped, and what it said is not given on. `ended` is as in [`Ran`].
    Stopped {
        ended: bool,
    },
    NotStarted(io::ErrorKind),
}

/// Who runs programs, and waits between two of them. A test answers for both.
pub trait Runner: Send + Sync {
    /// Ends the program and its scope once `stop` is set. It goes on by itself when the answer is
    /// not waited for.
    fn run(&self, job: Job, stop: Stop) -> Later<'_, Result<Ran, Trouble>>;

    fn sleep(&self, time: Duration) -> Later<'_, ()> {
        Box::pin(tokio::time::sleep(time))
    }

    /// Where the programs of a scope listen, by TCP. It waits for the user manager.
    fn listeners(&self, unit: &str) -> BTreeSet<SocketAddr> {
        listen::group(unit).map_or_else(BTreeSet::new, |group| listen::listeners(&group))
    }
}

/// The user's own service manager.
pub struct Systemd;

impl Runner for Systemd {
    fn run(&self, job: Job, stop: Stop) -> Later<'_, Result<Ran, Trouble>> {
        // A sandbox dies with the thread that started it (`bwrap --die-with-parent`), so one thread
        // starts the program and stays until it has ended. A runtime's own thread might not.
        let (answer, ran) = oneshot::channel();
        let started = thread::Builder::new()
            .name("jarvis-scope".into())
            .spawn(move || drop(answer.send(run(job, &stop, end))));
        Box::pin(async move {
            started.map_err(|error| Trouble::NotStarted(error.kind()))?;
            ran.await
                .unwrap_or(Err(Trouble::NotStarted(io::ErrorKind::Other)))
        })
    }
}

/// A program with only what `systemd-run` needs to reach the user manager.
fn launcher(command: &str) -> Command {
    let mut launcher = Command::new(command);
    launcher.env_clear().env("PATH", PATH);
    for name in ["XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"] {
        if let Some(value) = std::env::var_os(name) {
            launcher.env(name, value);
        }
    }
    launcher
}

/// `end` ends the scope it is given the name of, as [`end`] does.
fn run(job: Job, stop: &Stop, end: impl FnOnce(&str) -> bool) -> Result<Ran, Trouble> {
    let not_started = |error: io::Error| Trouble::NotStarted(error.kind());
    let (command, args) = job
        .command
        .split_first()
        .ok_or(Trouble::NotStarted(io::ErrorKind::InvalidInput))?;
    // One pipe for both, so that what it says stays in its order.
    let (output, writer) = io::pipe().map_err(not_started)?;
    fs::metadata(command).map_err(not_started)?;
    // It dies with this thread. One that this program left behind would go on before it has a scope by
    // which the caller can end it.
    let mut launcher = launcher(SETPRIV);
    launcher
        .args(["--pdeathsig", "KILL", "--"])
        .arg(command)
        .args(args)
        .stdin(job.input.map_or_else(Stdio::null, Stdio::from))
        .stdout(writer.try_clone().map_err(not_started)?)
        .stderr(writer)
        .preserved_fds(job.given);
    if stop.is_set() {
        return Err(Trouble::Stopped { ended: true });
    }
    if job.until.is_some_and(Until::is_over) {
        return Err(Trouble::NotStarted(io::ErrorKind::TimedOut));
    }
    let mut child = launcher.spawn().map_err(not_started)?;
    drop(launcher); // and with it this side's ends of the pipe
    job.live.0.pid.store(child.id(), Ordering::Release);
    let (read_all, read) = mpsc::channel::<()>();
    let reader = thread::Builder::new().name("jarvis-scope-output".into());
    let reader = reader.spawn({
        let live = job.live.clone();
        move || {
            drain(output, &live.0.output, job.keep);
            drop(read_all);
        }
    });
    let deadline = Instant::now() + job.limit;
    let mut status = None;
    while status.is_none() && !stop.is_set() {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            break;
        }
        status = wait(&mut child, left.min(CHECK));
    }
    let stopped = status.is_none() && stop.is_set();
    // First, for it may still wait for its scope: that would be made later, and what runs in it would
    // go on.
    let _ = child.kill();
    let _ = child.wait();
    let ended = end(&job.unit) && reader.is_ok();
    // The reader ends with the last program that could write.
    let _ = read.recv_timeout(END);
    if stopped {
        return Err(Trouble::Stopped { ended });
    }
    Ok(Ran {
        status: status.map(|status| {
            status
                .code()
                .or(status.signal().map(|by| -by))
                .unwrap_or(-1)
        }),
        output: job.live.output(),
        ended,
    })
}

/// Reads to the end and keeps the start, so that a program that writes without end neither waits nor
/// fills the memory.
fn drain(mut from: impl Read, kept: &Mutex<Vec<u8>>, keep: usize) {
    let mut chunk = vec![0; 64 * 1024];
    loop {
        match from.read(&mut chunk) {
            Ok(0) => return,
            Ok(count) => {
                let mut kept = kept.lock().unwrap_or_else(PoisonError::into_inner);
                let room = keep.saturating_sub(kept.len()).min(count);
                kept.extend_from_slice(&chunk[..room]);
            }
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(_) => return,
        }
    }
}

/// Waits for a program to end, for as long as `limit`.
fn wait(child: &mut Child, limit: Duration) -> Option<ExitStatus> {
    if let Ok(Some(status)) = child.try_wait() {
        return Some(status);
    }
    let pid = i32::try_from(child.id()).ok().and_then(Pid::from_raw)?;
    let limit = Timespec::try_from(limit).ok()?;
    match pidfd_open(pid, PidfdFlags::empty()) {
        Ok(pid) => {
            let _ = poll(&mut [PollFd::new(&pid, PollFlags::IN)], Some(&limit));
        }
        Err(_) => thread::sleep(Duration::from_millis(20)),
    }
    child.try_wait().ok().flatten()
}

/// Kills everything in the scope and waits until the user manager has it no more. False when that
/// was not seen in time.
pub fn end(unit: &str) -> bool {
    let scope = format!("{unit}.scope");
    let deadline = Instant::now() + END;
    if ask(&["kill", "--signal=SIGKILL", &scope]).is_none() {
        return false;
    }
    while Instant::now() < deadline {
        match ask(&["show", "--property=ActiveState", "--value", &scope]) {
            Some((true, state)) if matches!(state.trim(), "inactive" | "failed") => return true,
            Some(_) => thread::sleep(Duration::from_millis(50)),
            None => return false,
        }
    }
    false
}

/// Asks the user manager: whether it agreed, and what it said. None when it cannot be asked.
pub(crate) fn ask(args: &[&str]) -> Option<(bool, String)> {
    let mut asked = launcher(SYSTEMCTL)
        .arg("--user")
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let status = wait_until(&mut asked, Instant::now() + END);
    let mut said = String::new();
    let output = asked.stdout.take()?;
    output.take(4096).read_to_string(&mut said).ok()?;
    Some((status?.success(), said))
}

fn wait_until(child: &mut Child, deadline: Instant) -> Option<ExitStatus> {
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            let _ = child.kill();
            let _ = child.wait();
            return None;
        }
        if let Some(status) = wait(child, left) {
            return Some(status);
        }
    }
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use super::*;

    /// `systemd-run` waits for the service manager, and only then starts the program. One that was
    /// stopped meanwhile went on in a scope that nobody would end.
    #[test]
    fn a_program_that_is_stopped_before_it_has_a_scope_never_starts() {
        let folder = std::env::temp_dir().join(format!("jarvis-no-scope-{}", std::process::id()));
        fs::create_dir_all(&folder).unwrap();
        let (made, began) = (folder.join("made"), folder.join("began"));
        let launcher = format!(
            "until [ -e {} ]; do sleep 0.01; done; touch {}",
            made.display(),
            began.display()
        );
        let job = Job {
            command: ["/bin/sh", "-c", &launcher].map(OsString::from).to_vec(),
            unit: "jarvis-test-slow".into(),
            limit: Duration::from_secs(20),
            until: None,
            keep: 1000,
            input: None,
            given: Vec::new(),
            live: Live::default(),
            holds: Box::new(()),
        };
        let stop = Stop::default();
        stop.set();

        // The manager is slow: it makes the scope while it is asked to end it.
        let ran = run(job, &stop, |_| {
            fs::write(&made, "").unwrap();
            let asked = Instant::now();
            while !began.exists() && asked.elapsed() < Duration::from_secs(1) {
                thread::sleep(Duration::from_millis(10));
            }
            true
        });

        assert!(matches!(ran, Err(Trouble::Stopped { ended: true })));
        assert!(!began.exists());
        fs::remove_dir_all(&folder).unwrap();
    }
}
