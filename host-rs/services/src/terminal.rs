//! Asks for a key at the terminal, without showing what is typed.

use std::{
    fs::{File, OpenOptions},
    io::{self, IsTerminal as _, Read as _, Write as _},
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
};

use rustix::{
    event::{PollFd, PollFlags, Timespec, poll},
    termios::{LocalModes, OptionalActions, Termios, tcgetattr, tcsetattr},
};

use crate::{contract::said, keys::MOST_GIVEN, loading::interrupted};

/// The longest line that is read: a key, and what shows that it is too long.
const LONGEST: usize = 4098;

/// Why there is no key.
#[derive(Debug)]
pub enum NoKey {
    /// The terminal does not hide what is typed.
    Shown,
    /// The user pressed Ctrl+C.
    Interrupted,
    File(io::Error),
}

/// What is piped to this program or, when nothing is, typed at the terminal.
///
/// # Errors
///
/// It cannot be read, or the user does not want to go on.
pub fn given_key() -> Result<String, NoKey> {
    let input = io::stdin();
    if input.is_terminal() {
        return typed(Path::new("/dev/tty"), &interrupted());
    }
    // A letter has four bytes at most.
    let most = 4 * (MOST_GIVEN as u64 + 1);
    let mut text = String::new();
    let read = input.lock().take(most).read_to_string(&mut text);
    read.map_err(NoKey::File)?;
    Ok(text)
}

/// Shows what is typed again when it goes, whatever happened.
struct Hidden<'a> {
    terminal: &'a File,
    before: Termios,
}

impl Drop for Hidden<'_> {
    fn drop(&mut self) {
        let _ = tcsetattr(self.terminal, OptionalActions::Flush, &self.before);
        let mut terminal = self.terminal;
        let _ = terminal.write_all(b"\n");
    }
}

/// Reads one line from `terminal` while it does not show what is typed.
fn typed(terminal: &Path, stop: &AtomicBool) -> Result<String, NoKey> {
    let opened = OpenOptions::new().read(true).write(true).open(terminal);
    let mut terminal = &opened.map_err(NoKey::File)?;
    let before = tcgetattr(terminal).map_err(|_| NoKey::Shown)?;
    let mut hidden = before.clone();
    hidden.local_modes.remove(LocalModes::ECHO);
    let _shown_again = Hidden { terminal, before };
    tcsetattr(terminal, OptionalActions::Flush, &hidden).map_err(|_| NoKey::Shown)?;
    let asked = terminal.write_all(said("key_prompt", &[]).as_bytes());
    asked.map_err(NoKey::File)?;

    let mut line = Vec::new();
    while line.len() < LONGEST && line.last() != Some(&b'\n') {
        if stop.load(Ordering::Relaxed) {
            return Err(NoKey::Interrupted);
        }
        let mut waits = [PollFd::new(terminal, PollFlags::IN)];
        let pause = Timespec {
            tv_sec: 0,
            tv_nsec: 100_000_000,
        };
        match poll(&mut waits, Some(&pause)) {
            Ok(0) | Err(rustix::io::Errno::INTR) => continue,
            Ok(_) => {}
            Err(error) => return Err(NoKey::File(error.into())),
        }
        let mut some = [0; 512];
        match terminal.read(&mut some).map_err(NoKey::File)? {
            0 => break,
            read => line.extend_from_slice(&some[..read]),
        }
    }
    String::from_utf8(line).map_err(|error| NoKey::File(io::Error::other(error)))
}

#[cfg(test)]
mod tests {
    use std::{os::fd::OwnedFd, path::PathBuf, sync::mpsc, thread, time::Duration};

    use rustix::pty::{OpenptFlags, grantpt, openpt, ptsname, unlockpt};

    use super::*;

    /// A terminal: the side of its keys and screen, and its name.
    fn terminal() -> (OwnedFd, PathBuf) {
        let keys = openpt(OpenptFlags::RDWR | OpenptFlags::NOCTTY).unwrap();
        grantpt(&keys).unwrap();
        unlockpt(&keys).unwrap();
        let name = ptsname(&keys, Vec::new()).unwrap();
        (keys, name.into_string().unwrap().into())
    }

    /// Reads the screen until it shows `last`.
    fn seen(screen: &File, last: &str) -> String {
        let mut screen = screen;
        let mut all = Vec::new();
        let mut some = [0; 256];
        while !String::from_utf8_lossy(&all).contains(last) {
            let read = screen.read(&mut some).unwrap();
            all.extend_from_slice(&some[..read]);
        }
        String::from_utf8(all).unwrap()
    }

    fn shows_typing(name: &Path) -> bool {
        let file = OpenOptions::new().read(true).write(true).open(name);
        let modes = tcgetattr(file.unwrap()).unwrap().local_modes;
        modes.contains(LocalModes::ECHO)
    }

    #[test]
    fn a_typed_key_is_read_and_never_shown() {
        let (keys, name) = terminal();
        // Kept open, or the terminal would forget what the first reader set.
        let _open = OpenOptions::new()
            .read(true)
            .write(true)
            .open(&name)
            .unwrap();
        let screen = File::from(keys);
        let reads = name.clone();
        let reader = thread::spawn(move || typed(&reads, &AtomicBool::new(false)));
        let before = seen(&screen, "key: ");
        assert!(!shows_typing(&name));
        (&screen).write_all(b"secret\n").unwrap();
        assert_eq!(reader.join().unwrap().unwrap(), "secret\n");
        assert!(shows_typing(&name));
        let after = seen(&screen, "\n");
        assert!(!format!("{before}{after}").contains("secret"));
    }

    #[test]
    fn a_terminal_shows_typing_again_after_an_interrupt() {
        let (keys, name) = terminal();
        let _open = OpenOptions::new()
            .read(true)
            .write(true)
            .open(&name)
            .unwrap();
        let screen = File::from(keys);
        let (tell, told) = mpsc::channel();
        let reads = name.clone();
        let reader = thread::spawn(move || {
            let stop = std::sync::Arc::new(AtomicBool::new(false));
            tell.send(std::sync::Arc::clone(&stop)).unwrap();
            typed(&reads, &stop)
        });
        seen(&screen, "key: ");
        told.recv_timeout(Duration::from_secs(5))
            .unwrap()
            .store(true, Ordering::Relaxed);
        assert!(matches!(reader.join().unwrap(), Err(NoKey::Interrupted)));
        assert!(shows_typing(&name));
    }

    #[test]
    fn what_is_no_terminal_is_not_typed_at() {
        let stop = AtomicBool::new(false);
        assert!(matches!(
            typed(Path::new("/dev/null"), &stop),
            Err(NoKey::Shown)
        ));
    }
}
