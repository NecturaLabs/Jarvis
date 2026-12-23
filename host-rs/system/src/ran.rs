//! Runs a program for what it says, within a limit.

use std::{
    io::{self, Read, Write as _},
    process::{Child, Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

/// How long the output of a program that ended is waited for. One it left running may hold it open.
const TO_READ: Duration = Duration::from_secs(1);
/// So much of what it prints is read. After that it finds the pipe closed.
const MOST: u64 = 16 << 20;

pub struct Ran {
    /// `None` when a signal ended it.
    pub code: Option<i32>,
    pub out: Vec<u8>,
    pub err: Vec<u8>,
}

impl Ran {
    /// Runs `command` to its end, without input. One that takes longer than `most` is stopped, which
    /// is an error of the kind `TimedOut`.
    pub fn of(command: &mut Command, most: Duration) -> io::Result<Self> {
        Self::told(command, b"", most)
    }

    /// The same with `input` to read.
    pub fn told(command: &mut Command, input: &[u8], most: Duration) -> io::Result<Self> {
        let (reads, input) = (!input.is_empty(), input.to_owned());
        command.stdin(if reads { Stdio::piped() } else { Stdio::null() });
        command.stdout(Stdio::piped()).stderr(Stdio::piped());
        let mut child = command.spawn()?;
        if let Some(mut into) = child.stdin.take() {
            // One that ends without reading it all is judged by how it ended.
            thread::spawn(move || into.write_all(&input));
        }
        let out = child.stdout.take().map(read);
        let err = child.stderr.take().map(read);
        let ended = ended(&mut child, most)?;
        let whole = |from: Option<mpsc::Receiver<Vec<u8>>>| {
            let read = from.and_then(|from| from.recv_timeout(TO_READ).ok());
            read.unwrap_or_default()
        };
        Ok(Self {
            code: ended,
            out: whole(out),
            err: whole(err),
        })
    }

    pub fn succeeded(&self) -> bool {
        self.code == Some(0)
    }

    /// What it printed, without the space around it.
    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.out).trim().to_owned()
    }
}

fn read(from: impl Read + Send + 'static) -> mpsc::Receiver<Vec<u8>> {
    let (done, whole) = mpsc::channel();
    thread::spawn(move || {
        let mut all = Vec::new();
        let _ = from.take(MOST).read_to_end(&mut all);
        let _ = done.send(all);
    });
    whole
}

fn ended(child: &mut Child, most: Duration) -> io::Result<Option<i32>> {
    let until = Instant::now() + most;
    let mut pause = Duration::from_millis(1);
    loop {
        if let Some(status) = child.try_wait()? {
            return Ok(status.code());
        }
        if Instant::now() >= until {
            child.kill()?;
            // Not waited for without a limit: a driver that hangs may hold it.
            thread::sleep(Duration::from_millis(50));
            let _ = child.try_wait();
            return Err(io::ErrorKind::TimedOut.into());
        }
        thread::sleep(pause);
        pause = (pause * 2).min(Duration::from_millis(20));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn shell(does: &str, most: u64) -> io::Result<Ran> {
        Ran::of(
            Command::new("/bin/sh").args(["-c", does]),
            Duration::from_millis(most),
        )
    }

    #[test]
    fn all_a_program_prints_is_read_and_one_that_hangs_is_stopped() {
        // More than a pipe holds.
        let ran = shell("seq 50000; echo wrong >&2; exit 3", 20_000).unwrap();
        assert_eq!((ran.code, &*ran.err), (Some(3), &b"wrong\n"[..]));
        assert!(ran.text().ends_with("\n50000"));

        // More than a pipe holds, to one that reads it and to one that does not.
        let input = vec![b'x'; 1 << 20];
        for (does, says) in [("wc -c", "1048576"), ("echo no", "no")] {
            let mut command = Command::new("/bin/sh");
            let ran = Ran::told(command.args(["-c", does]), &input, Duration::from_secs(20));
            assert_eq!(ran.unwrap().text(), says);
        }

        let began = Instant::now();
        let slow = shell("exec sleep 30", 100).err().map(|why| why.kind());
        assert_eq!(slow, Some(io::ErrorKind::TimedOut));
        assert!(began.elapsed() < Duration::from_secs(10));
    }

    #[test]
    fn one_that_never_stops_printing_costs_no_more_than_the_limit() {
        let ran = shell("exec yes", 20_000).unwrap();
        assert_eq!((ran.code, ran.out.len()), (None, 16 << 20));
    }

    #[test]
    fn what_it_leaves_running_is_not_waited_for() {
        // More than a pipe holds, to one that reads it and to one that does not.
        let input = vec![b'x'; 1 << 20];
        for (does, says) in [("wc -c", "1048576"), ("echo no", "no")] {
            let mut command = Command::new("/bin/sh");
            let ran = Ran::told(command.args(["-c", does]), &input, Duration::from_secs(20));
            assert_eq!(ran.unwrap().text(), says);
        }

        let began = Instant::now();
        assert!(shell("sleep 30 & exit 0", 20_000).unwrap().succeeded());
        assert!(began.elapsed() < Duration::from_secs(10));
    }
}
