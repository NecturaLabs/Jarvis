//! A program of the desktop, run to its end.

use std::{
    collections::HashMap,
    io::{self, Read as _, Write as _},
    os::fd::AsFd as _,
    path::Path,
    process::{Child, Command, Stdio},
    sync::mpsc::{self, RecvTimeoutError},
    thread,
    time::{Duration, Instant},
};

use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    process::{Pid, PidfdFlags, pidfd_open},
};

/// What a program is started with, and nothing else. `PATH` says where it is looked for.
pub type Environment = HashMap<String, String>;

pub struct Limits<'a> {
    pub time: Duration,
    /// Whether nobody waits for it any more.
    pub is_stopped: &'a dyn Fn() -> bool,
    /// How much it may write.
    pub output: u64,
}

/// It has a program end with its parent.
const SETPRIV: &str = "/usr/bin/setpriv";
/// How often it is looked whether nobody waits any more.
const CHECK: Duration = Duration::from_millis(50);

pub struct Ran {
    pub done: bool,
    /// One byte more than the limit when it wrote too much.
    pub output: Vec<u8>,
    /// What it wrote as its errors, when that was asked for.
    pub errors: Vec<u8>,
}

/// A program that ends with the thread that started it, and so with this one.
fn command(name: &str, args: &[&str], environment: &Environment) -> io::Result<Command> {
    // Looked for here, as `Command` would go by the `PATH` of this program, which has none.
    let folders = environment.get("PATH").map_or("/usr/bin", String::as_str);
    let mut places = folders.split(':').map(|folder| format!("{folder}/{name}"));
    let place = places.find(|place| Path::new(place).is_file());
    let place = place.ok_or(io::ErrorKind::NotFound)?;
    let mut command = if Path::new(SETPRIV).is_file() {
        let mut command = Command::new(SETPRIV);
        command.args(["--pdeathsig", "KILL", "--", &place]);
        command
    } else {
        Command::new(place)
    };
    command.args(args).env_clear().envs(environment);
    Ok(command)
}

/// Runs a program and gives what it wrote. One that takes too long is killed, with an error that says
/// `TimedOut`, and so is one that nobody waits for, with `Interrupted`.
pub fn read(
    name: &str,
    args: &[&str],
    environment: &Environment,
    limits: &Limits,
) -> io::Result<Ran> {
    run(name, args, environment, limits, Stdio::null())
}

/// The same, with what it wrote as its errors.
pub fn said(
    name: &str,
    args: &[&str],
    environment: &Environment,
    limits: &Limits,
) -> io::Result<Ran> {
    run(name, args, environment, limits, Stdio::piped())
}

fn run(
    name: &str,
    args: &[&str],
    environment: &Environment,
    limits: &Limits,
    errors: Stdio,
) -> io::Result<Ran> {
    let until = Instant::now() + limits.time;
    let mut command = command(name, args, environment)?;
    command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(errors);
    let mut child = command.spawn()?;
    let most = limits.output + 1;
    let errors = child.stderr.take().map(|errors| all(errors, most));
    let read = all(child.stdout.take().ok_or(io::ErrorKind::Other)?, most);
    let output = loop {
        let left = until.saturating_duration_since(Instant::now());
        match read.recv_timeout(left.min(CHECK)) {
            Ok(output) => break output,
            Err(RecvTimeoutError::Disconnected) => return Err(kill(&mut child)),
            Err(RecvTimeoutError::Timeout) if (limits.is_stopped)() => {
                kill(&mut child);
                return Err(io::ErrorKind::Interrupted.into());
            }
            Err(RecvTimeoutError::Timeout) if left.is_zero() => return Err(kill(&mut child)),
            Err(RecvTimeoutError::Timeout) => {}
        }
    };
    let output = output?;
    if output.len() as u64 > limits.output {
        kill(&mut child);
        return Ok(Ran {
            done: true,
            output,
            errors: Vec::new(),
        });
    }
    let done = end(&mut child, until, &|| false)?;
    let left = until.saturating_duration_since(Instant::now());
    let errors = errors.and_then(|errors| errors.recv_timeout(left).ok()?.ok());
    Ok(Ran {
        done,
        output,
        errors: errors.unwrap_or_default(),
    })
}

/// Reads all that is written, on a thread of its own.
fn all(from: impl io::Read + Send + 'static, most: u64) -> mpsc::Receiver<io::Result<Vec<u8>>> {
    let (send, read) = mpsc::channel();
    thread::spawn(move || {
        let mut all = Vec::new();
        let read = from.take(most).read_to_end(&mut all);
        let _ = send.send(read.map(|_| all));
    });
    read
}

/// Runs a program that takes `input`. It may leave one behind that goes on, so nobody waits for the end
/// of what it writes, which goes nowhere.
pub fn give(
    name: &str,
    args: &[&str],
    environment: &Environment,
    input: Vec<u8>,
    time: Duration,
    is_stopped: &dyn Fn() -> bool,
) -> io::Result<bool> {
    let until = Instant::now() + time;
    let mut command = command(name, args, environment)?;
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let mut child = command.spawn()?;
    let taken = child.stdin.take();
    // It ends with the program that reads, at the latest.
    thread::spawn(move || taken.map(|mut taken| taken.write_all(&input)));
    end(&mut child, until, is_stopped)
}

/// How often it is looked whether anybody still wants it.
const LOOKS: Duration = Duration::from_millis(50);

/// Waits for its end, but no longer than somebody wants it, and says whether all went well.
fn end(child: &mut Child, until: Instant, is_stopped: &dyn Fn() -> bool) -> io::Result<bool> {
    let pid = Pid::from_child(child);
    let handle = pidfd_open(pid, PidfdFlags::empty())?;
    loop {
        let left = until.saturating_duration_since(Instant::now());
        let is_over = left.is_zero() || is_stopped();
        let left = Timespec::try_from(left.min(LOOKS)).map_err(io::Error::other)?;
        let mut watched = [PollFd::from_borrowed_fd(handle.as_fd(), PollFlags::IN)];
        match poll(&mut watched, Some(&left)) {
            Ok(0) if is_over => return Err(kill(child)),
            Ok(0) => {}
            Ok(_) => return Ok(child.wait()?.success()),
            Err(rustix::io::Errno::INTR) => {}
            Err(error) => {
                kill(child);
                return Err(error.into());
            }
        }
    }
}

fn kill(child: &mut Child) -> io::Error {
    let _ = child.kill();
    let _ = child.wait();
    io::ErrorKind::TimedOut.into()
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
mod tests {
    use super::*;

    const SHORT: Duration = Duration::from_millis(300);
    /// Far less than a program below sleeps, and enough for a busy PC.
    const SOON: Duration = Duration::from_secs(20);

    fn shell(script: &str, limits: &Limits) -> io::Result<Ran> {
        let environment = Environment::from([("PATH".to_owned(), "/usr/bin".to_owned())]);
        read("sh", &["-c", script], &environment, limits)
    }

    fn within(time: Duration) -> Limits<'static> {
        Limits {
            time,
            is_stopped: &|| false,
            output: 1000,
        }
    }

    #[test]
    fn a_program_that_nobody_waits_for_is_ended() {
        let start = Instant::now();
        let limits = Limits {
            is_stopped: &|| start.elapsed() > SHORT,
            ..within(SOON * 2)
        };
        let error = shell("exec sleep 60", &limits).err();
        let error = error.map(|error| error.kind());
        assert_eq!(error, Some(io::ErrorKind::Interrupted));
        assert!(start.elapsed() < SOON);
    }

    /// The parent of a program is the thread that waits for it.
    #[test]
    fn a_program_ends_with_its_parent() {
        let environment = Environment::from([("PATH".to_owned(), "/usr/bin".to_owned())]);
        let start = move || {
            let mut command = command("sleep", &["60"], &environment).unwrap();
            let mut child = command.stdout(Stdio::null()).spawn().unwrap();
            thread::sleep(SHORT); // until it is the program itself
            assert_eq!(child.try_wait().unwrap(), None);
            child
        };
        let mut child = thread::spawn(start).join().unwrap();
        assert!(!end(&mut child, Instant::now() + SOON, &|| false).unwrap());
    }

    #[test]
    fn a_program_that_hangs_is_ended() {
        // The second closes what is read first, so only its end is waited for.
        for script in ["exec sleep 60", "exec sleep 60 >&-", "sleep 60 & exit 0"] {
            let start = Instant::now();
            let error = shell(script, &within(SHORT))
                .err()
                .map(|error| error.kind());
            assert_eq!(error, Some(io::ErrorKind::TimedOut), "{script}");
            assert!(start.elapsed() < SOON, "{script}");
        }
    }

    #[test]
    fn a_program_that_writes_without_end_is_ended() {
        let start = Instant::now();
        let ran = shell("while :; do echo more; done", &within(SOON * 2)).unwrap();
        assert_eq!(ran.output.len(), 1001);
        assert!(start.elapsed() < SOON);
    }

    #[test]
    fn a_program_gets_only_the_environment_it_is_given() {
        let ran = shell("env; exit 3", &within(SOON)).unwrap();
        assert!(!ran.done);
        let output = String::from_utf8(ran.output).unwrap();
        assert!(output.contains("PATH=/usr/bin"));
        assert!(!output.contains("CARGO"), "{output}");
    }

    #[test]
    fn what_a_program_leaves_behind_is_not_waited_for() {
        let environment = Environment::from([("PATH".to_owned(), "/usr/bin".to_owned())]);
        let give = |script: &str, time| {
            let input = vec![0; 1 << 20]; // more than a pipe holds
            give("sh", &["-c", script], &environment, input, time, &|| false)
        };
        let start = Instant::now();
        assert!(give("cat >/dev/null; sleep 60 & exit 0", SOON * 2).unwrap());
        assert!(!give("exit 1", SOON * 2).unwrap()); // which took none of it
        let hangs = give("exec sleep 60", SHORT);
        assert_eq!(hangs.unwrap_err().kind(), io::ErrorKind::TimedOut);
        assert!(start.elapsed() < SOON);
    }

    #[test]
    fn a_program_that_hangs_ends_once_nobody_wants_it() {
        let environment = Environment::from([("PATH".to_owned(), "/usr/bin".to_owned())]);
        let start = Instant::now();
        let is_stopped = || start.elapsed() > SHORT;
        let script = ["-c", "exec sleep 60"];
        let hangs = give("sh", &script, &environment, vec![], SOON * 2, &is_stopped);
        assert!(hangs.is_err());
        assert!(start.elapsed() < SOON);
    }
}
