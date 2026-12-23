//! What a signal does to the question for a key: this program runs itself again at a terminal of
//! its own, once as the shell and once as what asks.

use std::{
    env,
    fs::File,
    io::{self, BufRead as _, BufReader, Write as _},
    os::{fd::OwnedFd, unix::process::ExitStatusExt as _},
    process::{ChildStderr, Command, ExitStatus, Stdio},
    sync::{Arc, atomic::AtomicBool},
    thread,
    time::Duration,
};

use jarvis_services::terminal::{NoKey, given_key};
use rustix::{
    io::Errno,
    process::{
        Pid, Resource, Rlimit, Signal, WaitOptions, WaitStatus, getpid, ioctl_tiocsctty,
        kill_process, setrlimit, setsid, waitpid,
    },
    pty::{OpenptFlags, grantpt, openpt, ptsname, unlockpt},
    termios::{LocalModes, tcgetattr},
};
use signal_hook::{consts::SIGINT, flag};

const ROLE: &str = "JARVIS_TEST_ROLE";
/// A signal that what asks is started to ignore.
const IGNORED: &str = "JARVIS_TEST_IGNORED";

/// This program again, for one of the two parts.
fn again(role: &str) -> Command {
    let mut command = Command::new(env::current_exe().unwrap());
    command.args([
        "--exact",
        "plays_its_part",
        "--nocapture",
        "--include-ignored",
    ]);
    command.env(ROLE, role);
    command
}

fn shown() -> bool {
    let modes = tcgetattr(io::stdin()).unwrap().local_modes;
    modes.contains(LocalModes::ECHO)
}

fn wait_until_hidden() {
    while shown() {
        thread::sleep(Duration::from_millis(10));
    }
}

/// Waits until `asker` ends or is stopped.
fn left_by(asker: Pid) -> WaitStatus {
    loop {
        match waitpid(Some(asker), WaitOptions::UNTRACED) {
            Err(Errno::INTR) => {}
            left => return left.unwrap().unwrap().1,
        }
    }
}

/// Starts the question at a terminal, and says what becomes of it.
fn shell() {
    setsid().unwrap();
    ioctl_tiocsctty(io::stdin()).unwrap();
    // Ctrl+C is for both.
    flag::register(SIGINT, Arc::new(AtomicBool::new(false))).unwrap();
    let ignored = env::var(IGNORED).unwrap_or_default();
    let mut asker = again("asker");
    let asker = match &*ignored {
        "" => asker.spawn().unwrap(),
        ignored => {
            let mut shell = Command::new("/bin/sh");
            shell.args(["-c", &format!("trap '' {ignored}; exec \"$@\""), "sh"]);
            shell.arg(asker.get_program()).args(asker.get_args());
            shell.env(ROLE, "asker").spawn().unwrap()
        }
    };
    let asker = Pid::from_child(&asker);
    wait_until_hidden();
    eprintln!("asks {asker}");
    let mut status = left_by(asker);
    if status.stopped() {
        eprintln!("stopped {}", shown());
        kill_process(asker, Signal::CONT).unwrap();
        wait_until_hidden();
        eprintln!("asks again");
        status = left_by(asker);
    }
    let ended = ExitStatus::from_raw(status.as_raw());
    eprintln!("ended {:?} {:?} {}", ended.code(), ended.signal(), shown());
}

fn asker() {
    // One byte: no dump of its memory, which takes long.
    let limit = Rlimit {
        current: Some(1),
        maximum: Some(1),
    };
    setrlimit(Resource::Core, limit).unwrap();
    match given_key() {
        Ok(key) => eprintln!("key {}", key.trim()),
        Err(NoKey::Interrupted) => {
            eprintln!("interrupted {}", shown());
            // By now the signal does what it does by itself.
            kill_process(getpid(), Signal::INT).unwrap();
            thread::sleep(Duration::from_secs(20));
        }
        Err(why) => panic!("{why:?}"),
    }
}

#[test]
#[ignore = "a part of the other tests, which start it"]
fn plays_its_part() {
    match env::var(ROLE).as_deref() {
        Ok("shell") => shell(),
        Ok("asker") => asker(),
        _ => {}
    }
}

/// The keys of the terminal, and the news from its shell, which ends when the keys are dropped.
#[expect(clippy::zombie_processes, reason = "the test ends soon after")]
fn asked(ignored: &str) -> (File, impl FnMut() -> String + use<>) {
    let keys: OwnedFd =
        openpt(OpenptFlags::RDWR | OpenptFlags::NOCTTY | OpenptFlags::CLOEXEC).unwrap();
    grantpt(&keys).unwrap();
    unlockpt(&keys).unwrap();
    let name = ptsname(&keys, Vec::new()).unwrap().into_string().unwrap();
    let terminal = File::options().read(true).write(true).open(name).unwrap();
    let mut shell = again("shell")
        .env(IGNORED, ignored)
        .stdin(terminal)
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut news = BufReader::<ChildStderr>::new(shell.stderr.take().unwrap()).lines();
    (keys.into(), move || news.next().unwrap().unwrap())
}

fn number(said: &str) -> Pid {
    let number = said.strip_prefix("asks ").unwrap().parse().unwrap();
    Pid::from_raw(number).unwrap()
}

#[test]
fn a_signal_ends_the_question_and_the_terminal_shows_typing_again() {
    for signal in [Signal::TERM, Signal::HUP, Signal::QUIT] {
        let (_keys, mut news) = asked("");
        kill_process(number(&news()), signal).unwrap();
        assert_eq!(news(), format!("ended None Some({}) true", signal.as_raw()));
    }
}

#[test]
fn a_signal_that_is_ignored_stays_so() {
    let (mut keys, mut news) = asked("HUP");
    kill_process(number(&news()), Signal::HUP).unwrap();
    keys.write_all(b"secret\n").unwrap();
    assert_eq!(news(), "key secret");
    assert_eq!(news(), "ended Some(0) None true");
}

#[test]
fn a_question_that_is_stopped_shows_typing_until_it_goes_on() {
    let (mut keys, mut news) = asked("");
    number(&news());
    keys.write_all(b"\x1a").unwrap();
    assert_eq!(news(), "stopped true");
    assert_eq!(news(), "asks again");
    keys.write_all(b"secret\n").unwrap();
    assert_eq!(news(), "key secret");
    assert_eq!(news(), "ended Some(0) None true");
}

#[test]
fn an_interrupt_ends_the_question_and_the_next_one_the_program() {
    let (mut keys, mut news) = asked("");
    number(&news());
    keys.write_all(b"\x03").unwrap();
    assert_eq!(news(), "interrupted true");
    assert_eq!(news(), "ended None Some(2) true");
}
