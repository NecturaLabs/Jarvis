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
    io::{self, Read, Write as _},
    net::SocketAddr,
    os::{
        fd::{AsRawFd as _, OwnedFd},
        unix::{net::UnixStream, process::ExitStatusExt as _},
    },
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

use crate::{listen, until::Until};

pub const SYSTEMD_RUN: &str = "/usr/bin/systemd-run";
const SETPRIV: &str = "/usr/bin/setpriv";
const SYSTEMCTL: &str = "/usr/bin/systemctl";
const BASH: &str = "/usr/bin/bash";
/// Runs where the program will, before it: it says that it is there, and becomes the program only when
/// it is told to. The other end of the socket is this program's, so it hears its end too.
const GATE: &str = r#"gate=$1; shift; echo >&"$gate"; read -r -u "$gate" go && [ "$go" = go ] || exit 1; exec {gate}>&-; exec -- "$@""#;
const PATH: &str = "/usr/local/bin:/usr/bin";
/// For the user manager to end a scope, and to answer each question about it.
pub const END: Duration = Duration::from_secs(10);
/// How often a running program checks whether it was stopped.
const CHECK: Duration = Duration::from_millis(250);

pub type Later<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// Says that work is not wanted any more. All copies share it.
#[derive(Clone, Default)]
pub struct Stop {
    set: Arc<AtomicBool>,
    asker: Option<Arc<OwnedFd>>,
    /// What this one is a part of.
    whole: Option<Arc<Stop>>,
    /// When the time for it is over.
    until: Option<Instant>,
}

impl Stop {
    /// For work that whoever holds the other end of the socket `asker` waits for. Once that is closed
    /// the work is not wanted, also before anybody has read so from the socket.
    pub fn asked_by(asker: Arc<OwnedFd>) -> Self {
        Self {
            asker: Some(asker),
            ..Self::default()
        }
    }

    /// For a part of the work. It stops with the whole, and the whole goes on without it.
    pub fn within(&self) -> Self {
        let whole = Self {
            asker: None, // the part asks for itself
            ..self.clone()
        };
        Self {
            set: Arc::default(),
            asker: self.asker.clone(),
            whole: Some(Arc::new(whole)),
            until: None,
        }
    }

    /// The same, which also stops at `until`.
    #[must_use]
    pub fn by(self, until: Instant) -> Self {
        Self {
            until: Some(until),
            ..self
        }
    }

    /// For other work of the same asker.
    pub fn another(&self) -> Self {
        Self {
            asker: self.asker.clone(),
            ..Self::default()
        }
    }

    pub fn set(&self) {
        self.set.store(true, Ordering::Release);
    }

    pub fn is_set(&self) -> bool {
        self.set.load(Ordering::Acquire)
            || self.whole.as_deref().is_some_and(Self::is_set)
            || self.until.is_some_and(|until| until <= Instant::now())
            || self.asker.as_deref().is_some_and(is_closed)
    }
}

/// Whether the other end of a socket was closed.
fn is_closed(socket: &OwnedFd) -> bool {
    let closed = PollFlags::RDHUP | PollFlags::HUP;
    let mut asked = [PollFd::new(socket, PollFlags::RDHUP)];
    poll(&mut asked, Some(&Timespec::default())).is_ok() && asked[0].revents().intersects(closed)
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

/// One program to run. The command line starts with [`SYSTEMD_RUN`], which names `unit` as the scope,
/// and its own words end with the first `--`. The program is what follows.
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
pub fn launcher(command: &str) -> Command {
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
    let command = job
        .command
        .first()
        .ok_or(Trouble::NotStarted(io::ErrorKind::InvalidInput))?;
    // One pipe for both, so that what it says stays in its order.
    let (output, writer) = io::pipe().map_err(not_started)?;
    fs::metadata(command).map_err(not_started)?;
    let words = job.command.iter().position(|word| word == "--");
    let (own, program) = job.command.split_at(words.map_or(0, |at| at + 1));
    let (gate, theirs) = UnixStream::pair().map_err(not_started)?;
    let number = theirs.as_raw_fd().to_string();
    let mut given = job.given;
    given.push(theirs.into());
    // It dies with this thread: what this program left behind would run on without a limit of ours.
    let mut launcher = launcher(SETPRIV);
    launcher
        .args(["--pdeathsig", "KILL", "--"])
        .args(own)
        .args([BASH, "-c", GATE, "jarvis", &number])
        .args(program)
        .stdin(job.input.map_or_else(Stdio::null, Stdio::from))
        .stdout(writer.try_clone().map_err(not_started)?)
        .stderr(writer)
        .preserved_fds(given);
    if stop.is_set() {
        return Err(Trouble::Stopped { ended: true });
    }
    if job.until.is_some_and(Until::is_over) {
        return Err(Trouble::NotStarted(io::ErrorKind::TimedOut));
    }
    let mut child = launcher.spawn().map_err(not_started)?;
    drop(launcher); // and with it this side's ends of the pipe and of the gate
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
    if let Err(trouble) = let_go(gate, stop, job.until, deadline) {
        // It is one process until it is told to go on, so nothing else can run on. Its scope can stay,
        // empty, when it was made just as the process ended.
        let _ = child.kill();
        let _ = child.wait();
        end(&job.unit);
        return Err(trouble);
    }
    let mut status = None;
    while status.is_none() && !stop.is_set() {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            break;
        }
        status = wait(&mut child, left.min(CHECK));
    }
    let stopped = status.is_none() && stop.is_set();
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

/// Waits until a program is in its scope and lets it start, if it is still wanted then. Whoever ends
/// the scope from now on ends the program, and one that this program does not let go never starts, also
/// when this one is killed. A launcher that failed is no trouble here: its status says so.
fn let_go(
    mut gate: UnixStream,
    stop: &Stop,
    until: Option<Until>,
    deadline: Instant,
) -> Result<(), Trouble> {
    let mut is_there = false;
    loop {
        if stop.is_set() {
            return Err(Trouble::Stopped { ended: true });
        }
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() || until.is_some_and(Until::is_over) {
            return Err(Trouble::NotStarted(io::ErrorKind::TimedOut));
        }
        if is_there {
            let _ = gate.write_all(b"go\n");
            return Ok(());
        }
        let _ = gate.set_read_timeout(Some(left.min(CHECK)));
        match gate.read(&mut [0]) {
            Ok(0) => return Ok(()),
            Ok(_) => is_there = true,
            Err(_) => {}
        }
    }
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

/// Kills everything in the scope and waits until the user manager has it no more. It is stopped as
/// well: one whose launcher was killed as it was made stays, with nothing in it. False when its end was
/// not seen in time.
pub fn end(unit: &str) -> bool {
    end_by(unit, ask)
}

/// `ask` asks the user manager, as [`ask`] does.
fn end_by(unit: &str, ask: impl Fn(&[&str]) -> Option<(bool, String)>) -> bool {
    let scope = format!("{unit}.scope");
    let deadline = Instant::now() + END;
    for how in [["kill", "--signal=SIGKILL"], ["stop", "--no-block"]] {
        if ask(&[how[0], how[1], &scope]).is_none() {
            return false;
        }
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

    use std::path::{Path, PathBuf};

    use super::*;

    /// A program behind a slow service manager: the launcher waits for the scope, which is there with
    /// the file `made`. The program writes `began`.
    struct Slow {
        folder: PathBuf,
        stop: Stop,
        /// The scopes it was asked to end.
        ended: Mutex<Vec<String>>,
    }

    impl Slow {
        fn new(name: &str) -> Self {
            let folder = format!("jarvis-slow-{name}-{}", std::process::id());
            let folder = std::env::temp_dir().join(folder);
            fs::create_dir_all(&folder).unwrap();
            let stop = Stop::default();
            Self {
                folder,
                stop,
                ended: Mutex::default(),
            }
        }

        fn has(&self, name: &str) -> bool {
            self.folder.join(name).exists()
        }

        fn wait_for(&self, name: &str) {
            let began = Instant::now();
            while !self.has(name) {
                assert!(began.elapsed() < Duration::from_secs(10), "no {name}");
                thread::sleep(Duration::from_millis(5));
            }
        }

        fn job(&self) -> Job {
            let folder = self.folder.display();
            let launcher = format!(
                "shift; echo \"$*\" > {folder}/waits; until [ -e {folder}/made ]; do sleep 0.01; done; exec \"$@\""
            );
            let program = format!("touch {folder}/began");
            let command = [
                "/bin/sh", "-c", &launcher, "sh", "--", "/bin/sh", "-c", &program,
            ];
            Job {
                command: command.map(OsString::from).to_vec(),
                unit: "jarvis-test-slow".into(),
                limit: Duration::from_secs(20),
                until: None,
                keep: 1000,
                input: None,
                given: Vec::new(),
                live: Live::default(),
                holds: Box::new(()),
            }
        }

        /// Runs the job, does `meanwhile` while it waits for its scope, and makes that.
        fn run(&self, job: Job, meanwhile: impl FnOnce()) -> Result<Ran, Trouble> {
            let ran = thread::scope(|threads| {
                let end = |unit: &str| {
                    self.ended.lock().unwrap().push(unit.to_owned());
                    true
                };
                let running = threads.spawn(move || run(job, &self.stop, end));
                self.wait_for("waits");
                meanwhile();
                fs::write(self.folder.join("made"), "").unwrap();
                running.join().unwrap()
            });
            // One that was left behind would start now.
            thread::sleep(Duration::from_millis(200));
            ran
        }
    }

    impl Drop for Slow {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.folder);
        }
    }

    #[test]
    fn a_part_stops_with_the_whole_and_the_whole_goes_on_without_it() {
        let (asker, theirs) = UnixStream::pair().unwrap();
        let whole = Stop::asked_by(Arc::new(theirs.into()));
        let (one, other) = (whole.within(), whole.within());
        let (inner, apart) = (one.within(), one.another());
        one.set();
        assert!(one.is_set() && inner.is_set());
        assert!(!whole.is_set() && !other.is_set());
        whole.set();
        assert!(other.is_set());
        assert!(!apart.is_set()); // it has only the asker in common
        // Closed for every copy: a child that another test starts holds one until it is its own program.
        asker.shutdown(std::net::Shutdown::Both).unwrap();
        assert!(apart.is_set());
    }

    /// The launcher can be killed just as its scope is made, and nothing is in that then.
    #[test]
    fn a_scope_that_was_left_empty_is_gone_at_once() {
        let asked = Mutex::new(Vec::new());
        let began = Instant::now();
        let gone = end_by("jarvis-x", |args| {
            let mut asked = asked.lock().unwrap();
            asked.push(args[0].to_owned());
            let stopped = asked.iter().any(|one| one == "stop");
            Some((true, if stopped { "inactive" } else { "active" }.to_owned()))
        });
        assert!(gone && began.elapsed() < Duration::from_secs(5));
        assert_eq!(*asked.lock().unwrap(), ["kill", "stop", "show"]);
    }

    #[test]
    fn a_program_that_is_still_wanted_starts_once_it_has_its_scope() {
        let slow = Slow::new("wanted");
        let ran = slow.run(slow.job(), || assert!(!slow.has("began")));
        assert_eq!(ran.unwrap().status, Some(0));
        assert!(slow.has("began"));
        let started = fs::read_to_string(slow.folder.join("waits")).unwrap();
        assert!(
            started.starts_with(BASH) && started.contains(GATE),
            "{started}"
        );
    }

    /// It was said to have ended, and went on in a scope that was made later.
    #[test]
    fn a_program_that_is_stopped_before_it_has_a_scope_never_starts() {
        let slow = Slow::new("stopped");
        let job = slow.job();
        let live = job.live.clone();
        let ran = slow.run(job, || slow.stop.set());
        assert!(matches!(ran, Err(Trouble::Stopped { ended: true })));
        assert!(!slow.has("began"));
        let launcher = format!("/proc/{}", live.pid());
        assert!(!Path::new(&launcher).exists(), "it still waits");
        // The scope can be there without it: made while it ended, and empty.
        assert_eq!(*slow.ended.lock().unwrap(), ["jarvis-test-slow"]);

        let slow = Slow::new("before");
        slow.stop.set();
        let job = slow.job();
        let live = job.live.clone();
        let ran = run(job, &slow.stop, |_| true);
        assert!(matches!(ran, Err(Trouble::Stopped { ended: true })));
        assert_eq!(live.pid(), 0);
    }

    /// Whoever asked has said by then that it does not know what the program did, and ended the scope.
    #[test]
    fn a_program_that_nobody_asks_for_any_more_never_starts() {
        let (asker, ours) = UnixStream::pair().unwrap();
        let mut slow = Slow::new("hung-up");
        slow.stop = Stop::asked_by(Arc::new(ours.into()));
        let ran = slow.run(slow.job(), || drop(asker));
        assert!(matches!(ran, Err(Trouble::Stopped { ended: true })));
        assert!(!slow.has("began"));

        let slow = Slow::new("late");
        let mut job = slow.job();
        job.until = Some(Until::after(Duration::from_secs_f64(0.5)));
        let ran = slow.run(job, || thread::sleep(Duration::from_millis(600)));
        assert!(matches!(
            ran,
            Err(Trouble::NotStarted(io::ErrorKind::TimedOut))
        ));
        assert!(!slow.has("began"));
    }

    /// It may have waited for its scope for long.
    #[test]
    fn a_program_that_is_there_is_let_go_only_while_it_is_wanted() {
        let goes = |stop: &Stop, until: Option<Until>, limit: Duration| {
            let (ours, mut gate) = UnixStream::pair().unwrap();
            gate.write_all(b"\n").unwrap();
            let let_go = let_go(ours, stop, until, Instant::now() + limit);
            let mut heard = String::new();
            let _ = gate.read_to_string(&mut heard); // an end with something unread is an error
            assert_eq!(let_go.is_ok(), heard == "go\n");
            let_go.is_ok()
        };
        let (long, later) = (
            Duration::from_secs(20),
            Some(Until::after(Duration::from_secs_f64(20.0))),
        );
        assert!(goes(&Stop::default(), later, long));
        assert!(!goes(&Stop::default(), Some(Until::default()), long));
        assert!(!goes(&Stop::default(), later, Duration::ZERO));
        let stopped = Stop::default();
        stopped.set();
        assert!(!goes(&stopped, later, long));
        let (asker, theirs) = UnixStream::pair().unwrap();
        let asked = Stop::asked_by(Arc::new(theirs.into()));
        assert!(goes(&asked.another(), later, long));
        drop(asker);
        // A child that another test starts holds a copy of it until it is its own program.
        let began = Instant::now();
        while !asked.is_set() && began.elapsed() < long {
            thread::sleep(Duration::from_millis(1));
        }
        assert!(!goes(&asked, later, long));
        assert!(!goes(&asked.another(), later, long));
    }

    /// Nothing else ends it: it has a scope only after its caller has looked for one, and this
    /// program's end is no signal to it before `setpriv` has asked for that.
    #[test]
    fn a_program_never_starts_when_this_one_is_gone() {
        for when in ["heard", "unread", "before"] {
            let slow = Slow::new(when);
            let (mut gate, theirs) = UnixStream::pair().unwrap();
            let began = slow.folder.join("began");
            let mut command = Command::new(BASH);
            command
                .args([
                    "-c",
                    GATE,
                    "jarvis",
                    &theirs.as_raw_fd().to_string(),
                    "touch",
                ])
                .arg(&began)
                .stderr(Stdio::null())
                .preserved_fds(vec![theirs.into()]);
            let ended = if when == "before" {
                drop(gate);
                command.status()
            } else {
                let mut child = command.spawn().unwrap();
                drop(command);
                poll(&mut [PollFd::new(&gate, PollFlags::IN)], None).unwrap();
                if when == "heard" {
                    assert_eq!(gate.read(&mut [0; 8]).unwrap(), 1);
                }
                drop(gate);
                child.wait()
            };
            assert!(!ended.unwrap().success());
            assert!(!began.exists());
        }
    }
}
