//! A program of the desktop, run to its end.

use std::{
    collections::HashMap,
    io::{self, Read as _, Write as _},
    os::fd::AsFd as _,
    process::{Child, Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    process::{Pid, PidfdFlags, pidfd_open},
};

/// What a program is started with, and nothing else. `PATH` says where it is looked for.
pub type Environment = HashMap<String, String>;

pub struct Limits {
    pub time: Duration,
    /// How much it may write.
    pub output: u64,
}

pub struct Ran {
    pub done: bool,
    /// One byte more than the limit when it wrote too much.
    pub output: Vec<u8>,
}

fn command(name: &str, args: &[&str], environment: &Environment) -> Command {
    // Looked for here, as `Command` would go by the `PATH` of this program, which has none.
    let folders = environment.get("PATH").map_or("/usr/bin", String::as_str);
    let mut places = folders.split(':').map(|folder| format!("{folder}/{name}"));
    let place = places.find(|place| std::path::Path::new(place).is_file());
    let mut command = Command::new(place.unwrap_or_else(|| format!("/nonexistent/{name}")));
    command.args(args).env_clear().envs(environment);
    command
}

/// Runs a program and gives what it wrote. One that takes too long is killed, with an error that says
/// `TimedOut`.
pub fn read(
    name: &str,
    args: &[&str],
    environment: &Environment,
    limits: &Limits,
) -> io::Result<Ran> {
    let until = Instant::now() + limits.time;
    let mut command = command(name, args, environment);
    command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    let mut child = command.spawn()?;
    let output = child.stdout.take();
    let (send, read) = mpsc::channel();
    let most = limits.output + 1;
    thread::spawn(move || {
        let mut all = Vec::new();
        let read = output.map(|output| output.take(most).read_to_end(&mut all));
        let _ = send.send(read.transpose().map(|_| all));
    });
    let Ok(output) = read.recv_timeout(until.saturating_duration_since(Instant::now())) else {
        return Err(kill(&mut child));
    };
    let output = output?;
    if output.len() as u64 > limits.output {
        kill(&mut child);
        return Ok(Ran { done: true, output });
    }
    let done = end(&mut child, until)?;
    Ok(Ran { done, output })
}

/// Runs a program that takes `input`. It may leave one behind that goes on, so nobody waits for the end
/// of what it writes, which goes nowhere.
pub fn give(
    name: &str,
    args: &[&str],
    environment: &Environment,
    input: Vec<u8>,
    time: Duration,
) -> io::Result<bool> {
    let until = Instant::now() + time;
    let mut command = command(name, args, environment);
    command
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    let mut child = command.spawn()?;
    let taken = child.stdin.take();
    // It ends with the program that reads, at the latest.
    thread::spawn(move || taken.map(|mut taken| taken.write_all(&input)));
    end(&mut child, until)
}

/// Waits for its end, and says whether all went well.
fn end(child: &mut Child, until: Instant) -> io::Result<bool> {
    let pid = Pid::from_child(child);
    let handle = pidfd_open(pid, PidfdFlags::empty())?;
    loop {
        let left = until.saturating_duration_since(Instant::now());
        let left = Timespec::try_from(left).map_err(io::Error::other)?;
        let mut watched = [PollFd::from_borrowed_fd(handle.as_fd(), PollFlags::IN)];
        match poll(&mut watched, Some(&left)) {
            Ok(0) => return Err(kill(child)),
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

    fn within(time: Duration) -> Limits {
        Limits { time, output: 1000 }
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
            give("sh", &["-c", script], &environment, input, time)
        };
        let start = Instant::now();
        assert!(give("cat >/dev/null; sleep 60 & exit 0", SOON * 2).unwrap());
        assert!(!give("exit 1", SOON * 2).unwrap()); // which took none of it
        let hangs = give("exec sleep 60", SHORT);
        assert_eq!(hangs.unwrap_err().kind(), io::ErrorKind::TimedOut);
        assert!(start.elapsed() < SOON);
    }
}
