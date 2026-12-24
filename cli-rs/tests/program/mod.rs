//! Programs that a test writes and then starts. Each test program that needs one takes this file in.
use std::{
    io::Write as _,
    path::Path,
    process::{Command, Stdio},
};

/// Writes a program that can be started at once, with these rights (`"700"`).
///
/// Another process writes it. A program that another thread starts holds, until it runs, every file
/// that this process had open, and Linux starts no file that is open to be written ("Text file
/// busy").
pub fn write(path: &Path, holds: &[u8], rights: &str) {
    let mut writes = Command::new("/bin/sh")
        .args(["-c", r#"cat >"$1" && chmod "$2" "$1""#, "sh"])
        .args([path.as_os_str(), rights.as_ref()])
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    writes.stdin.take().unwrap().write_all(holds).unwrap();
    assert!(writes.wait().unwrap().success(), "{}", path.display());
}
