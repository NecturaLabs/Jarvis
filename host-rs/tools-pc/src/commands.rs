//! Runs commands for the user. Who may ask for one is the caller's to know: it has the request.

use std::sync::Arc;

use jarvis_program::{
    log::{Level, Outcome},
    request,
};
use jarvis_system::scope::{Job, Leash, Ran, Runner, Stop, Trouble};
use serde_json::{Value, json};
use tokio::sync::RwLock;

use crate::{
    background::{self, Jobs},
    coding,
    facts::say_shell,
    failed::Failed,
    read, shell,
};

/// All copies share what runs.
#[derive(Clone)]
pub struct Commands {
    pub(crate) runner: Arc<dyn Runner>,
    pub(crate) jobs: Jobs,
    /// Held for reading by whatever is not over yet.
    working: Arc<RwLock<()>>,
}

/// What a command leaves behind when it did not run to an end of its own.
#[derive(Debug, PartialEq, Eq)]
pub enum No {
    /// In words for the model. Nothing was run.
    Said(String),
    /// The same, for the folder that it was to run in: the words may name what others put there.
    Folder(Failed),
    /// Its request was stopped, and so was the command. `ended` is as in [`Ran`].
    Stopped { ended: bool },
}

impl Commands {
    pub fn new(runner: Arc<dyn Runner>) -> Self {
        Self {
            runner,
            jobs: Jobs::default(),
            working: Arc::default(),
        }
    }

    pub fn knows(name: &str) -> bool {
        const NAMES: [&str; 6] = [
            "pc_shell",
            "bind_project",
            "run_command",
            "start_command",
            "stop_command",
            "stop_commands",
        ];
        NAMES.contains(&name)
    }

    /// Does one call, and nothing when Python must. A call that is given up ends its command.
    pub async fn call(&self, name: &str, args: Value, setting: Value, stop: Stop) -> Option<Value> {
        let _leash = Leash(stop.clone());
        let done = match name {
            "pc_shell" => shell::run(self, &read(args)?, &read(setting)?, stop).await,
            "run_command" => coding::run(self, read(args)?, read(setting)?, stop).await,
            "bind_project" => match coding::bind(read(args)?, read(setting)?).await? {
                // A name that is no text cannot be told to Python, which then finds it by itself.
                Ok(folder) => return folder.to_str().map(|folder| json!({"done": folder})),
                Err(no) => Err(no),
            },
            "start_command" => coding::start(self, read(args)?, read(setting)?, &stop).await,
            "stop_command" => {
                let done = background::stop(self, &read(args)?).await;
                return Some(
                    done.map_or_else(|| json!({"unknown": true}), |done| json!({"done": done})),
                );
            }
            "stop_commands" => {
                background::stop_all(self, &read(args)?).await;
                return Some(json!({"done": true}));
            }
            _ => return None,
        };
        Some(match done {
            Ok(done) => json!({"done": done}),
            Err(No::Said(text)) => json!({"failed": Failed::new(text)}),
            Err(No::Folder(failed)) => {
                let mut failed = json!(failed);
                failed["names_paths"] = true.into();
                json!({"failed": failed})
            }
            Err(No::Stopped { ended }) => json!({"stopped": true, "ended": ended}),
        })
    }

    /// Runs one job, and waits with the end of this program until nothing of it is left.
    pub(crate) async fn run(&self, mut job: Job, stop: Stop) -> Result<Ran, No> {
        job.holds = Box::new((job.holds, self.working.clone().read_owned().await));
        let ran = self.runner.run(job, stop).await;
        let ended = match &ran {
            Ok(Ran { ended, .. }) | Err(Trouble::Stopped { ended }) => *ended,
            Err(Trouble::NotStarted(_)) => true,
        };
        if !ended {
            failed("end", "unseen");
        }
        ran.map_err(|trouble| match trouble {
            Trouble::Stopped { ended } => No::Stopped { ended },
            Trouble::NotStarted(error) => not_started(&format!("{error:?}")),
        })
    }

    /// Ends the commands in the background, and waits until no command runs any more. The calls must
    /// have ended or been stopped before.
    pub async fn finish(&self) {
        self.jobs.stop();
        drop(self.working.write().await);
    }
}

/// A command that never ran, and why, for the log.
pub(crate) fn not_started(why: &str) -> No {
    failed("start", why);
    No::Said(say_shell("not_started", &[]))
}

/// Which step of a command failed, and why. Never the command.
fn failed(what: &'static str, why: &str) {
    request::event(
        Level::Warning,
        "commands.failed",
        "A command could not be started, or not be seen to end",
    )
    .code("what", what)
    .outcome(Outcome::Failed)
    .error(why)
    .write();
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::{
        any::Any,
        ffi::OsString,
        io::ErrorKind,
        sync::{Mutex, PoisonError},
        time::Duration,
    };

    use jarvis_system::scope::Later;
    use tokio::{task::yield_now, time::timeout};

    use super::*;

    /// Nearer than the time that every command here is asked with.
    const FAR: Duration = Duration::from_secs(1_000_000_000);

    /// Runs nothing. It gives one answer, or none for as long as somebody waits.
    #[derive(Default)]
    struct Stand {
        answer: Mutex<Option<Result<Ran, Trouble>>>,
        asked: Mutex<Vec<(Vec<OsString>, Stop)>>,
        /// Whether it was given the far time that it was asked with.
        until: Mutex<Vec<Option<bool>>>,
        held: Mutex<Vec<Box<dyn Any + Send>>>,
    }

    impl Runner for Stand {
        fn run(&self, job: Job, stop: Stop) -> Later<'_, Result<Ran, Trouble>> {
            lock(&self.asked).push((job.command, stop));
            lock(&self.until).push(job.until.map(|until| until.left() > FAR));
            lock(&self.held).push(job.holds);
            let answer = lock(&self.answer).take();
            Box::pin(async move {
                match answer {
                    Some(answer) => answer,
                    None => std::future::pending().await,
                }
            })
        }
    }

    fn lock<T>(what: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
        what.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn made(answer: Option<Result<Ran, Trouble>>) -> (Arc<Stand>, Commands) {
        let stand = Arc::new(Stand {
            answer: Mutex::new(answer),
            ..Stand::default()
        });
        (stand.clone(), Commands::new(stand))
    }

    async fn shell(commands: &Commands, start: &str, stop: Stop) -> Option<Value> {
        let unit = "jarvis-shell-test";
        let args = json!({"command": "ls", "start": start, "unit": unit, "until": 1e12});
        let setting = json!({
            "home": "/home/me",
            "workspace": "/nonexistent",
            "timeout_s": 20.0,
            "memory_max_mib": 64,
            "cpu_percent": 100,
            "tasks_max": 8,
            "room": 1000,
        });
        commands.call("pc_shell", args, setting, stop).await
    }

    #[tokio::test]
    async fn a_command_that_would_start_elsewhere_is_not_run() {
        let (stand, commands) = made(None);
        let said = shell(&commands, "/home/me/else", Stop::default()).await;
        let text = said.unwrap()["failed"]["text"].to_string();
        assert!(text.contains("nothing was run"), "{text}");
        assert!(lock(&stand.asked).is_empty());
    }

    #[tokio::test]
    async fn a_command_that_never_ran_and_one_that_was_stopped_are_told_apart() {
        let (_, commands) = made(Some(Err(Trouble::NotStarted(ErrorKind::NotFound))));
        let said = shell(&commands, "/home/me", Stop::default()).await.unwrap();
        assert_eq!(said["failed"]["text"], "the command could not be started.");
        let (_, commands) = made(Some(Err(Trouble::Stopped { ended: true })));
        let said = shell(&commands, "/home/me", Stop::default()).await;
        assert_eq!(said, Some(json!({"stopped": true, "ended": true})));
        let (_, commands) = made(Some(Err(Trouble::Stopped { ended: false })));
        let said = shell(&commands, "/home/me", Stop::default()).await;
        assert_eq!(said, Some(json!({"stopped": true, "ended": false})));
    }

    #[tokio::test]
    async fn a_call_that_is_given_up_stops_its_command() {
        let (stand, commands) = made(None);
        let short = Duration::from_millis(20);
        let waited = timeout(short, shell(&commands, "/home/me", Stop::default())).await;
        assert!(waited.is_err());
        let asked = lock(&stand.asked);
        assert_eq!(asked[0].0.last().unwrap(), "ls");
        assert!(asked[0].1.is_set());
        assert_eq!(*lock(&stand.until), [Some(true)]);
    }

    /// The program would leave a command of the user's behind.
    #[tokio::test]
    async fn the_end_waits_until_nothing_of_a_command_is_left() {
        let (stand, commands) = made(Some(Ok(Ran {
            status: Some(0),
            output: String::new(),
            ended: true,
        })));
        assert!(
            shell(&commands, "/home/me", Stop::default())
                .await
                .is_some()
        );
        let mut end = Box::pin(commands.finish());
        assert!(timeout(Duration::from_millis(20), &mut end).await.is_err());
        lock(&stand.held).clear();
        yield_now().await;
        assert!(timeout(Duration::from_secs(5), end).await.is_ok());
    }
}
