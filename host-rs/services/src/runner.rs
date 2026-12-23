//! Runs the programs of an update.

use std::{
    env,
    ffi::OsStr,
    io::{self, Read},
    os::unix::process::{CommandExt as _, ExitStatusExt as _},
    path::Path,
    process::{Child, Command, ExitStatus, Stdio},
    sync::{
        Arc, Mutex, PoisonError,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant},
};

use rustix::{
    io::Errno,
    process::{Pid, Signal, kill_process},
};
use signal_hook::{
    consts::{SIGHUP, SIGINT, SIGTERM},
    flag,
};

use crate::{
    contract::{UPDATES, of_updates},
    place::Place,
    python::trouble,
    signals::heard,
    ways::{Call, Ended, Ways},
};

/// How long a program that is told to end may take, to put away what it was at.
const TO_END: Duration = Duration::from_secs(5);
/// How long after a program that failed a signal may still come that ended it.
const TO_HEAR: Duration = Duration::from_millis(200);
/// How long the output of a program that ended is waited for. One it left running may keep it open.
const TO_READ: Duration = Duration::from_secs(1);
/// How often it is asked whether a program is to be stopped.
const TO_ASK: Duration = Duration::from_millis(500);
/// So much of its output is kept.
pub const MOST: usize = 16 << 20;

/// Runs each program as the user, without the variables that lead Git to another checkout.
///
/// While there is one, Ctrl+C, a closed terminal and a stop of the service end the program that
/// runs and not `jarvisctl`, which can then put things back.
pub struct Runner<'a> {
    place: &'a Place,
    stopped: Arc<AtomicBool>,
    undisturbed: bool,
}

impl<'a> Runner<'a> {
    /// # Errors
    ///
    /// The signals cannot be taken.
    pub fn new(place: &'a Place) -> io::Result<Self> {
        let stopped = Arc::default();
        for signal in heard(&[SIGINT, SIGTERM, SIGHUP]) {
            flag::register(signal, Arc::clone(&stopped))?;
        }
        Ok(Self {
            place,
            stopped,
            undisturbed: false,
        })
    }

    /// One that takes no signals: Ctrl+C ends this program too, as it does without an update.
    pub fn of_a_look(place: &'a Place) -> Self {
        Self {
            place,
            stopped: Arc::default(),
            undisturbed: false,
        }
    }

    /// No program begins once the user has stopped the update.
    fn go_on(&self) -> Result<(), String> {
        match self.stopped() {
            true => Err(of_updates("interrupted", &[])),
            false => Ok(()),
        }
    }

    fn command(&self, call: &Call<'_>) -> Command {
        let mut args = call.started_by.iter().chain(call.args);
        let mut command = Command::new(args.next().map_or("", String::as_str));
        command.args(args).current_dir(call.within);
        command.stdin(Stdio::null());
        if call.alone {
            command.env_clear();
        } else {
            for name in &UPDATES.own.git_context {
                command.env_remove(name);
            }
            command.envs(&UPDATES.own.environment);
            command.env("UV_PROJECT_ENVIRONMENT", call.within.join(".venv"));
        }
        command.env("PATH", &self.place.search);
        command.envs(call.with.iter().copied());
        if self.undisturbed {
            // Ctrl+C reaches every program of the terminal's group.
            command.process_group(0);
        }
        command
    }

    /// Whether there is a program to start. What starts it would say so in words of its own.
    fn has(&self, program: &str) -> bool {
        env::split_paths(&self.place.search).any(|folder| folder.join(program).is_file())
    }

    /// Waits for a program to end. An error says why it was stopped.
    fn ended(&self, mut child: Child, call: &Call<'_>) -> Result<ExitStatus, String> {
        let until = Instant::now() + call.most;
        let mut pause = Duration::from_millis(1);
        let mut asked = Instant::now();
        loop {
            let ended = child.try_wait().map_err(|why| named(&why, call))?;
            if ended.is_some_and(|status| !status.success()) && !self.stopped() {
                // A stop of the service reaches its programs, too. One may end before this one
                // hears of it, which is no fault of that program.
                thread::sleep(TO_HEAR);
            }
            let interrupted = self.stopped();
            if let Some(status) = ended.filter(|_| !interrupted) {
                return Ok(status);
            }
            let why = if interrupted {
                Some(of_updates("interrupted", &[]))
            } else if Instant::now() >= until {
                let seconds = call.most.as_secs().to_string();
                let about = [("name", &*short(call)), ("seconds", &seconds)];
                Some(of_updates("too_slow", &about))
            } else if asked.elapsed() >= TO_ASK && call.too_much.is_some_and(|is| is()) {
                Some(of_updates("was_stopped", &[("name", &short(call))]))
            } else {
                if asked.elapsed() >= TO_ASK {
                    asked = Instant::now();
                }
                None
            };
            if let Some(why) = why {
                // The number of a program that ended may be another one's by now.
                if ended.is_none() {
                    stop(&mut child);
                }
                return Err(why);
            }
            thread::sleep(pause);
            pause = (pause * 2).min(Duration::from_millis(50));
        }
    }
}

/// The name of a program, without its folder.
fn short(call: &Call<'_>) -> String {
    let name = Path::new(&call.args[0]).file_name();
    name.map_or_else(|| call.args[0].clone(), text)
}

fn text(name: &OsStr) -> String {
    name.to_string_lossy().into_owned()
}

fn named(why: &io::Error, call: &Call<'_>) -> String {
    trouble(why, &call.args[0])
}

/// Ends a program. Git, told to end, takes its locks away. Killed, it leaves them, and nothing in
/// the checkout can be put back.
fn stop(child: &mut Child) {
    if let Some(program) = i32::try_from(child.id()).ok().and_then(Pid::from_raw) {
        let _ = kill_process(program, Signal::TERM);
    }
    let until = Instant::now() + TO_END;
    while Instant::now() < until {
        if !matches!(child.try_wait(), Ok(None)) {
            return;
        }
        thread::sleep(Duration::from_millis(20));
    }
    let _ = child.kill();
    let _ = child.wait();
}

/// Reads what a program prints, beside it.
struct Printed {
    held: Arc<Mutex<Vec<u8>>>,
    whole: mpsc::Receiver<()>,
}

impl Printed {
    /// With `only_start` nobody listens any more once all that is kept was said. That ends most
    /// programs.
    fn of(mut from: impl Read + Send + 'static, only_start: bool) -> Self {
        let held = Arc::new(Mutex::new(Vec::new()));
        let (done, whole) = mpsc::channel();
        let to = Arc::clone(&held);
        thread::spawn(move || {
            let mut some = [0; 8192];
            while let Ok(read @ 1..) = from.read(&mut some) {
                let mut held = to.lock().unwrap_or_else(PoisonError::into_inner);
                let room = MOST - held.len();
                held.extend_from_slice(&some[..read.min(room)]);
                if only_start && held.len() == MOST {
                    break;
                }
            }
            drop(from);
            let _ = done.send(());
        });
        Self { held, whole }
    }

    /// All of it, once the program has ended.
    fn read(self) -> String {
        let _ = self.whole.recv_timeout(TO_READ);
        let held = self.held.lock().unwrap_or_else(PoisonError::into_inner);
        String::from_utf8_lossy(&held).into_owned()
    }
}

/// The exit code. As in Python, a program that a signal ended has the signal's number below zero.
fn code(status: ExitStatus) -> i32 {
    let signal = || -status.signal().unwrap_or(1);
    status.code().unwrap_or_else(signal)
}

impl Ways for Runner<'_> {
    fn run(&mut self, call: &Call<'_>) -> Result<Ended, String> {
        self.go_on()?;
        let mut command = self.command(call);
        command.stdout(Stdio::piped()).stderr(Stdio::piped());
        if !call.started_by.is_empty() && !self.has(&call.args[0]) {
            return Err(named(&Errno::NOENT.into(), call));
        }
        let mut child = command.spawn().map_err(|why| named(&why, call))?;
        let start = call.only_start;
        let out = child.stdout.take().map(|out| Printed::of(out, start));
        let err = child.stderr.take().map(|err| Printed::of(err, start));
        let status = self.ended(child, call)?;
        Ok(Ended {
            code: code(status),
            out: out.map(Printed::read).unwrap_or_default(),
            err: err.map(Printed::read).unwrap_or_default(),
        })
    }

    fn shown(&mut self, call: &Call<'_>) -> Result<i32, String> {
        self.go_on()?;
        let child = self.command(call).spawn();
        let child = child.map_err(|why| named(&why, call))?;
        self.ended(child, call).map(code)
    }

    fn stopped(&self) -> bool {
        self.stopped.load(Ordering::Relaxed) && !self.undisturbed
    }

    fn undisturbed(&mut self, on: bool) {
        self.undisturbed = on;
    }
}

#[cfg(test)]
mod tests {
    use jarvis_settings::folders::Folders;

    use super::*;

    fn place(home: &Path) -> Place {
        let folders = Folders {
            home: home.into(),
            config: home.join("config"),
            state: home.join("state"),
            data: home.join("data"),
        };
        Place::new(&folders, false, Path::new("/j/bin/python")).unwrap()
    }

    fn shell(within: &Path, does: &str, most: Duration, runner: &mut Runner<'_>) -> Ended {
        let args = ["/bin/sh", "-c", does].map(str::to_owned);
        let with = [("MINE", "1")];
        let call = Call {
            with: &with,
            ..Call::of(&args, within, most)
        };
        runner.run(&call).unwrap_or_else(|why| Ended {
            code: i32::MIN,
            out: String::new(),
            err: why,
        })
    }

    const LONG: Duration = Duration::from_secs(20);

    fn runner(place: &Place) -> Runner<'_> {
        Runner {
            place,
            stopped: Arc::default(),
            undisturbed: false,
        }
    }

    #[test]
    fn a_program_gets_the_variables_of_an_update_and_all_it_prints_is_read() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let mut runner = runner(&place);
        let does = "echo $MINE $GIT_TERMINAL_PROMPT $GIT_NO_REPLACE_OBJECTS $UV_PROJECT_ENVIRONMENT; \
                    seq 50000; echo wrong >&2; exit 3";
        let done = shell(home.path(), does, LONG, &mut runner);
        let first = format!("1 0 1 {}/.venv", home.path().display());
        assert_eq!((done.code, &*done.err), (3, "wrong\n"));
        assert_eq!(done.out.lines().next(), Some(&*first));
        assert_eq!(done.out.lines().last(), Some("50000"));
        // A program that a signal ended did not succeed.
        assert_eq!(shell(home.path(), "kill -9 $$", LONG, &mut runner).code, -9);
    }

    #[test]
    fn nothing_leads_git_to_another_checkout() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let runner = runner(&place);
        let args = ["git".to_owned()];
        let call = Call::of(&args, home.path(), LONG);
        let command = runner.command(&call);
        for name in [
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_CONFIG_COUNT",
        ] {
            let gone = command.get_envs().any(|one| one == (name.as_ref(), None));
            assert!(gone, "{name}");
        }
    }

    #[test]
    fn a_program_that_takes_too_long_is_told_to_end_first() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let mut runner = runner(&place);
        let does = "trap 'echo away >put; exit 0' TERM; while :; do sleep 0.05; done";
        let done = shell(home.path(), does, Duration::from_secs(1), &mut runner);
        assert_eq!(done.err, "sh ran past 1 s and was stopped");
        assert!(home.path().join("put").exists());
    }

    #[test]
    fn only_so_much_of_what_a_program_prints_is_kept() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let does = "head -c 20000000 /dev/zero; echo end >&2";
        let done = shell(home.path(), does, LONG, &mut runner(&place));
        assert_eq!((done.code, done.out.len(), &*done.err), (0, MOST, "end\n"));
    }

    #[test]
    fn one_whose_start_is_enough_ends_once_that_was_said() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let args = ["/usr/bin/yes".to_owned()];
        let call = Call {
            only_start: true,
            ..Call::of(&args, home.path(), LONG)
        };
        let done = runner(&place).run(&call).unwrap();
        assert_ne!(done.code, 0);
        assert_eq!(done.out.len(), MOST);
    }

    #[test]
    fn what_a_program_leaves_running_is_not_waited_for() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let began = Instant::now();
        let done = shell(
            home.path(),
            "sleep 30 & echo said",
            LONG,
            &mut runner(&place),
        );
        assert_eq!((done.code, &*done.out), (0, "said\n"));
        assert!(began.elapsed() < LONG);
    }

    #[test]
    fn a_stop_ends_the_program_that_runs_but_not_one_that_puts_things_back() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let mut runner = runner(&place);
        runner.stopped.store(true, Ordering::Relaxed);
        let done = shell(home.path(), "sleep 30", LONG, &mut runner);
        assert_eq!(done.err, "interrupted");
        runner.undisturbed(true);
        let done = shell(home.path(), "sleep 0.2; echo back", LONG, &mut runner);
        assert_eq!((done.code, &*done.out), (0, "back\n"));
        runner.undisturbed(false);
        let done = shell(home.path(), "touch begun", LONG, &mut runner);
        assert_eq!(done.err, "interrupted");
        assert!(!home.path().join("begun").exists());
    }

    #[test]
    fn one_that_is_alone_gets_nothing_of_the_user() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let args = ["/usr/bin/env".to_owned()];
        let call = Call {
            with: &[("MINE", "1")],
            alone: true,
            ..Call::of(&args, home.path(), LONG)
        };
        let done = runner(&place).run(&call).map(|done| done.out);
        let mut lines: Vec<_> = done.iter().flat_map(|out| out.lines()).collect();
        lines.sort_unstable();
        let path = format!("PATH={}", place.search.to_string_lossy());
        assert_eq!(lines, ["MINE=1", &path]);
    }

    #[test]
    fn a_program_that_makes_too_much_is_told_to_end() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let args = ["/bin/sleep", "30"].map(str::to_owned);
        let call = Call {
            too_much: Some(&|| true),
            ..Call::of(&args, home.path(), LONG)
        };
        let done = runner(&place).run(&call).map(|done| done.code);
        assert_eq!(done, Err("sleep was stopped".to_owned()));
    }

    #[test]
    fn a_program_that_is_not_there_is_named() {
        let home = tempfile::tempdir().unwrap();
        let place = place(home.path());
        let args = ["/nowhere/git".to_owned()];
        let call = Call::of(&args, home.path(), LONG);
        let Err(why) = runner(&place).run(&call) else {
            panic!("it ran");
        };
        assert_eq!(why, "[Errno 2] No such file or directory: '/nowhere/git'");
    }
}
