//! Commands that go on in the background: a project's server, a watcher.
//!
//! Each keeps running in a sandbox and a scope of its own until it is stopped, its time runs out, it
//! listens for more than this PC, or this program ends. It is stopped by its scope, never by a name.

use std::{
    collections::BTreeSet,
    net::{Ipv4Addr, SocketAddr, TcpListener},
    sync::{Arc, Mutex, OnceLock, PoisonError},
    time::Duration,
};

use jarvis_system::scope::{Job, Leash, Live, Stop};
use jarvis_tools_web::text::cut_inert;
use serde::Deserialize;
use tokio::{
    sync::watch,
    task::spawn_blocking,
    time::{Instant, sleep, timeout},
};

use crate::{
    commands::{Commands, No},
    facts::{CODING, say_background, say_shell},
    limits::{Done, general},
};

/// How often a new command is asked whether it listens yet.
const LOOK: Duration = Duration::from_millis(200);

/// Which command, and whose: each conversation has its own.
#[derive(Debug, PartialEq, Eq, Deserialize)]
pub struct Named {
    id: String,
    whose: String,
    /// Nobody else keeps commands of this conversation, so one that is not here is told as unknown.
    #[serde(default)]
    says_unknown: bool,
}

#[derive(Debug, Deserialize)]
pub struct Whose {
    whose: String,
}

/// A command to start, with what is said of it.
pub(crate) struct New {
    pub id: String,
    pub whose: String,
    pub command: String,
    pub port: u16,
    pub hours: f64,
    /// Of the same conversation, at once.
    pub most: usize,
    /// Characters that the result may hold.
    pub room: usize,
    pub job: Job,
}

#[derive(Clone, Default)]
pub(crate) struct Jobs(Arc<Mutex<All>>);

#[derive(Default)]
struct All {
    running: Vec<Arc<Kept>>,
    /// Which ones have ended, and nothing else of them.
    ended: Vec<Named>,
}

struct Kept {
    id: String,
    whose: String,
    command: String,
    unit: String,
    live: Live,
    stop: Stop,
    /// Why it was stopped, when it did not end by itself.
    why: OnceLock<String>,
    /// How it ended.
    over: watch::Receiver<Option<Over>>,
}

#[derive(Clone)]
enum Over {
    Ended(Option<i32>),
    Stopped,
    /// Something of it may still run: its scope was not seen to be gone.
    Left {
        stopped: bool,
    },
    NotStarted(String),
}

impl Kept {
    fn is_over(&self) -> bool {
        self.over.borrow().is_some()
    }

    /// Waits until nothing of it is left. That takes a scope's end at most, once it is stopped.
    async fn end(&self) -> Over {
        let mut over = self.over.clone();
        let ended = over.wait_for(Option::is_some).await;
        let lost = Over::Left { stopped: true };
        match ended {
            Ok(over) => over.clone().unwrap_or(lost),
            Err(_) => lost,
        }
    }

    /// Where it listens now. One that listens for more than this PC is stopped.
    async fn listens(&self, commands: &Commands) -> BTreeSet<SocketAddr> {
        let (runner, unit) = (commands.runner.clone(), self.unit.clone());
        let found = spawn_blocking(move || runner.listeners(&unit)).await;
        let found = found.unwrap_or_default();
        let mut wide: Vec<String> = found
            .iter()
            .filter(|at| !is_this_pc(at))
            .map(|at| at.ip().to_string())
            .collect();
        if !wide.is_empty() {
            wide.sort();
            let _ = self
                .why
                .set(say_background("wide", &[("addresses", &wide.join(", "))]));
            self.stop.set();
        }
        found
    }
}

/// `127.0.0.1` and `::1`, and no other loopback address: a page would not be opened there.
fn is_this_pc(at: &SocketAddr) -> bool {
    matches!(&*at.ip().to_string(), "127.0.0.1" | "::1")
}

/// A port on this PC that nothing listens on now.
pub(crate) fn free_port() -> std::io::Result<u16> {
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
    Ok(listener.local_addr()?.port())
}

impl Jobs {
    fn all(&self) -> std::sync::MutexGuard<'_, All> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn running(&self, whose: &str) -> Vec<Arc<Kept>> {
        let all = self.all();
        let running = all.running.iter().filter(|job| job.whose == whose);
        running.cloned().collect()
    }

    /// Lets go of a command that has ended, and of what it said.
    fn ended(&self, job: &Arc<Kept>) {
        let mut all = self.all();
        all.running.retain(|other| !Arc::ptr_eq(other, job));
        all.ended.push(Named {
            id: job.id.clone(),
            whose: job.whose.clone(),
            says_unknown: false,
        });
    }

    /// Asks every command to end. [`Commands::finish`] then waits until none is left.
    pub fn stop(&self) {
        for job in &self.all().running {
            job.stop.set();
        }
    }
}

/// What was not done, in words. `NOT_RUN` of `jarvis/wording.py`.
fn not_run(why: &str, step: &str) -> Done {
    let step = if step.is_empty() {
        String::new()
    } else {
        format!(" {step}")
    };
    Done {
        text: format!("Not run: {why}.{step}"),
        spoken: String::new(),
        ok: false,
        acted: false,
    }
}

/// What is said of a command that was not seen to end. `UNCERTAIN` of `jarvis/wording.py`.
fn left(output: &str) -> Done {
    let output = match output {
        "" => String::new(),
        output => format!("\n{output}"),
    };
    Done {
        text: format!("Uncertain: {}.{output}", say_shell("left", &[])),
        spoken: String::new(),
        ok: false,
        acted: true,
    }
}

fn start_of(command: &str, characters: usize) -> String {
    command.chars().take(characters).collect()
}

/// Starts a command, and waits until it listens, ends, or has had time enough to do either.
pub(crate) async fn start(commands: &Commands, new: New, stop: &Stop) -> Result<Done, No> {
    let (over, seen) = watch::channel(None);
    let job = Arc::new(Kept {
        id: new.id,
        whose: new.whose,
        command: new.command,
        unit: new.job.unit.clone(),
        live: new.job.live.clone(),
        stop: stop.another(),
        why: OnceLock::new(),
        over: seen,
    });
    {
        let mut all = commands.jobs.all();
        let running: Vec<_> = all
            .running
            .iter()
            .filter(|other| other.whose == job.whose)
            .map(|other| format!("{} ({})", other.id, start_of(&other.command, 40)))
            .collect();
        if running.len() >= new.most {
            let count = running.len().to_string();
            let with = [("count", &*count), ("running", &running.join(", "))];
            let step = say_background("full_step", &[]);
            return Ok(not_run(&say_background("full", &with), &step));
        }
        all.running.push(job.clone());
    }
    // A call that is given up while it waits leaves nothing that nobody was told of.
    let leash = Leash(job.stop.clone());
    let running = commands.clone();
    let (own, kept) = (job.stop.clone(), job.clone());
    tokio::spawn(async move {
        let ended = match running.run(new.job, own).await {
            Ok(ran) if ran.ended => Over::Ended(ran.status),
            Ok(_) => Over::Left { stopped: false },
            Err(No::Said(text)) => Over::NotStarted(text),
            Err(No::Stopped { ended: false }) => Over::Left { stopped: true },
            Err(No::Stopped { ended: true } | No::Folder(_)) => Over::Stopped,
        };
        running.jobs.ended(&kept);
        let _ = over.send(Some(ended));
    });
    let deadline = Instant::now() + Duration::from_secs_f64(CODING.background.settle_s);
    let mut listens = BTreeSet::new();
    while listens.is_empty() && !job.is_over() && !stop.is_set() && Instant::now() < deadline {
        listens = job.listens(commands).await;
        if listens.is_empty() {
            let _ = timeout(LOOK, job.end()).await;
        }
    }
    // The user has given it up, and may not hear of a command that goes on.
    if stop.is_set() {
        job.stop.set();
    }
    let over = if job.is_over() || job.stop.is_set() {
        Some(job.end().await)
    } else {
        None
    };
    let output = job.live.output();
    let output = cut_inert(&output, new.room / 2);
    if let Some(over) = over {
        let why = match (over, job.why.get()) {
            (Over::NotStarted(text), _) => return Err(No::Said(text)),
            (Over::Left { stopped: true }, None) => return Err(No::Stopped { ended: false }),
            (Over::Left { .. }, _) => return Ok(left(output)),
            (_, Some(why)) => why.clone(),
            (Over::Ended(status), None) => {
                let status = status.unwrap_or(-1).to_string();
                say_background("ended", &[("status", &status)])
            }
            (Over::Stopped, None) => return Err(No::Stopped { ended: true }),
        };
        let why = say_background("failed", &[("why", &why)]);
        return Ok(Done {
            text: format!("Failed: {why}.\n{output}"),
            spoken: String::new(),
            ok: false,
            acted: true,
        });
    }
    leash.off();
    tokio::spawn(watch_over(commands.clone(), job.clone()));
    let mut ports: Vec<u16> = listens.iter().map(SocketAddr::port).collect();
    ports.sort_unstable();
    ports.dedup();
    let place = if ports.is_empty() {
        say_background("silent", &[("port", &new.port.to_string())])
    } else {
        let ports = ports.iter();
        let links: Vec<_> = ports
            .map(|port| format!("http://127.0.0.1:{port}/"))
            .collect();
        links.join(", ")
    };
    let head = say_background(
        "started",
        &[
            ("id", &job.id),
            ("unit", &job.unit),
            ("pid", &job.live.pid().to_string()),
            ("where", &place),
            ("hours", &general(new.hours)),
        ],
    );
    Ok(Done {
        text: format!("{head}\n{output}"),
        spoken: String::new(),
        ok: true,
        acted: true,
    })
}

/// Stops a command the moment it is seen to listen for more than this PC.
async fn watch_over(commands: Commands, job: Arc<Kept>) {
    let pause = Duration::from_secs_f64(CODING.background.watch_s);
    while !job.is_over() && job.why.get().is_none() {
        job.listens(&commands).await;
        tokio::select! {
            () = sleep(pause) => {}
            _ = job.end() => {}
        }
    }
}

/// Stops one command. Nothing when this program never had it: another may have, and ended.
pub(crate) async fn stop(commands: &Commands, named: &Named) -> Option<Done> {
    let running = commands.jobs.running(&named.whose);
    let Some(known) = running.into_iter().find(|job| job.id == named.id) else {
        let has_ended = commands.jobs.all().ended.contains(named);
        return (has_ended || named.says_unknown).then(|| unknown(commands, named));
    };
    known.stop.set();
    if matches!(known.end().await, Over::Left { .. }) {
        return Some(left(""));
    }
    let command = start_of(&known.command, 60);
    let text = say_background("stopped", &[("id", &known.id), ("command", &command)]);
    Some(Done {
        text,
        spoken: String::new(),
        ok: true,
        acted: true,
    })
}

fn unknown(commands: &Commands, named: &Named) -> Done {
    let running = commands.jobs.running(&named.whose);
    let running: Vec<_> = running.iter().map(|job| &*job.id).collect();
    let running = if running.is_empty() {
        "none".to_owned()
    } else {
        running.join(", ")
    };
    let why = say_background("unknown", &[("id", &named.id), ("running", &running)]);
    not_run(&why, "")
}

/// Ends every command of a conversation, which is gone.
pub(crate) async fn stop_all(commands: &Commands, whose: &Whose) {
    let running = commands.jobs.running(&whose.whose);
    for job in &running {
        job.stop.set();
    }
    for job in &running {
        job.end().await;
    }
    let mut all = commands.jobs.all();
    all.ended.retain(|job| job.whose != whose.whose);
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use jarvis_system::scope::{Later, Ran, Runner, Trouble};

    use super::*;

    /// A server that ends once it is stopped, though nobody sees that.
    struct Server;

    impl Runner for Server {
        fn run(&self, _: Job, stop: Stop) -> Later<'_, Result<Ran, Trouble>> {
            Box::pin(async move {
                while !stop.is_set() {
                    sleep(Duration::from_millis(5)).await;
                }
                Err(Trouble::Stopped { ended: false })
            })
        }

        fn listeners(&self, _: &str) -> BTreeSet<SocketAddr> {
            BTreeSet::from([(Ipv4Addr::LOCALHOST, 5173).into()])
        }
    }

    /// Each may have said 64 KB, and a conversation can go on for days.
    #[tokio::test]
    async fn only_the_name_is_kept_of_a_command_that_has_ended() {
        let commands = Commands::new(Arc::new(Server));
        let job = Job {
            command: Vec::new(),
            unit: "jarvis-coding-test".into(),
            limit: Duration::from_secs(60),
            until: None,
            keep: 100,
            input: None,
            given: Vec::new(),
            live: Live::default(),
            holds: Box::new(()),
        };
        let new = New {
            id: "a".into(),
            whose: "me".into(),
            command: "serve it".into(),
            port: 5173,
            hours: 1.0,
            most: 1,
            room: 1000,
            job,
        };
        assert!(start(&commands, new, &Stop::default()).await.unwrap().ok);
        assert_eq!(commands.jobs.all().running.len(), 1);

        let named = Named {
            id: "a".into(),
            whose: "me".into(),
            says_unknown: false,
        };
        let done = stop(&commands, &named).await.unwrap();
        assert!(done.text.starts_with("Uncertain: "), "{}", done.text);
        assert!(commands.jobs.all().running.is_empty());
        let again = stop(&commands, &named).await.unwrap();
        assert!(
            again.text.ends_with("a runs (running: none)."),
            "{}",
            again.text
        );

        let whose = Whose { whose: "me".into() };
        stop_all(&commands, &whose).await;
        assert!(stop(&commands, &named).await.is_none());
    }
}
