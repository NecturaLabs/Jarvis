//! A program of the system that is asked, and waited for only so long.

use std::{
    io::Read as _,
    path::Path,
    process::{Command, Stdio},
    sync::mpsc,
    thread,
    time::{Duration, Instant},
};

use crate::Unknown;

/// More than what is told of hundreds of drives.
const LARGEST: u64 = 16 << 20;

/// What a program writes, once it went well. It is ended when it is late.
pub fn run(program: &Path, args: &[&str], until: Instant) -> Result<Vec<u8>, Unknown> {
    const PAUSE: Duration = Duration::from_millis(2);
    let left = || until.saturating_duration_since(Instant::now());
    if left().is_zero() {
        return Err(Unknown::Late);
    }
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| Unknown::NoAnswer)?;
    let (send, done) = mpsc::channel();
    if let Some(output) = child.stdout.take() {
        let read = move || {
            let mut said = Vec::new();
            let read = output.take(LARGEST).read_to_end(&mut said);
            let _ = send.send(read.map(|_| said));
        };
        // Without one there is nobody to send, which is no answer.
        drop(thread::Builder::new().spawn(read));
    }
    let said = done.recv_timeout(left());
    let status = loop {
        match child.try_wait() {
            Ok(None) if said.is_ok() && !left().is_zero() => thread::sleep(PAUSE),
            Ok(status) => break status,
            Err(_) => break None,
        }
    };
    if status.is_none() {
        let _ = child.kill();
        let _ = child.wait();
    }
    match (said, status) {
        (Ok(Ok(said)), Some(status)) if status.success() => Ok(said),
        (Err(mpsc::RecvTimeoutError::Timeout), _) | (Ok(Ok(_)), None) => Err(Unknown::Late),
        _ => Err(Unknown::NoAnswer),
    }
}
