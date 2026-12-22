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
    facts::{CODING, say_background},
    limits::{Done, general},
};

/// How often a new command is asked whether it listens yet.
const LOOK: Duration = Duration::from_millis(200);

/// Which command, and whose: each conversation has its own.
#[derive(Debug, Deserialize)]
pub struct Named {
    id: String,
    whose: String,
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
pub(crate) struct Jobs(Arc<Mutex<Vec<Arc<Kept>>>>);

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
        ended.map_or(Over::Stopped, |over| over.clone().unwrap_or(Over::Stopped))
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
    fn all(&self) -> std::sync::MutexGuard<'_, Vec<Arc<Kept>>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn running(&self, whose: &str) -> Vec<Arc<Kept>> {
        let all = self.all();
        let running = all
            .iter()
            .filter(|job| job.whose == whose && !job.is_over());
        running.cloned().collect()
    }

    /// Asks every command to end. [`Commands::finish`] then waits until none is left.
    pub fn stop(&self) {
        for job in self.all().iter() {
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

fn start_of(command: &str, characters: usize) -> String {
    command.chars().take(characters).collect()
}

/// Starts a command, and waits until it listens, ends, or has had time enough to do either.
pub(crate) async fn start(commands: &Commands, new: New) -> Result<Done, No> {
    let (over, seen) = watch::channel(None);
    let job = Arc::new(Kept {
        id: new.id,
        whose: new.whose,
        command: new.command,
        unit: new.job.unit.clone(),
        live: new.job.live.clone(),
        stop: Stop::default(),
        why: OnceLock::new(),
        over: seen,
    });
    {
        let mut all = commands.jobs.all();
        let running: Vec<_> = all
            .iter()
            .filter(|other| other.whose == job.whose && !other.is_over())
            .map(|other| format!("{} ({})", other.id, start_of(&other.command, 40)))
            .collect();
        if running.len() >= new.most {
            let count = running.len().to_string();
            let with = [("count", &*count), ("running", &running.join(", "))];
            let step = say_background("full_step", &[]);
            return Ok(not_run(&say_background("full", &with), &step));
        }
        all.push(job.clone());
    }
    // A call that is given up while it waits leaves nothing that nobody was told of.
    let leash = Leash(job.stop.clone());
    let running = commands.clone();
    let stop = job.stop.clone();
    tokio::spawn(async move {
        let ended = match running.run(new.job, stop).await {
            Ok(ran) => Over::Ended(ran.status),
            Err(No::Said(text)) => Over::NotStarted(text),
            Err(_) => Over::Stopped,
        };
        let _ = over.send(Some(ended));
    });
    let deadline = Instant::now() + Duration::from_secs_f64(CODING.background.settle_s);
    let mut listens = BTreeSet::new();
    while listens.is_empty() && !job.is_over() && Instant::now() < deadline {
        listens = job.listens(commands).await;
        if listens.is_empty() {
            let _ = timeout(LOOK, job.end()).await;
        }
    }
    let over = if job.is_over() || job.why.get().is_some() {
        Some(job.end().await)
    } else {
        None
    };
    let output = job.live.output();
    let output = cut_inert(&output, new.room / 2);
    if let Some(over) = over {
        let why = match (over, job.why.get()) {
            (Over::NotStarted(text), _) => return Err(No::Said(text)),
            (_, Some(why)) => why.clone(),
            (Over::Ended(status), None) => {
                let status = status.unwrap_or(-1).to_string();
                say_background("ended", &[("status", &status)])
            }
            (Over::Stopped, None) => return Err(No::Stopped),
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
    let known = {
        let all = commands.jobs.all();
        let mut all = all.iter();
        all.find(|job| job.id == named.id && job.whose == named.whose)
            .cloned()
    }?;
    if known.is_over() {
        return Some(unknown(commands, named));
    }
    known.stop.set();
    known.end().await;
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
    commands.jobs.all().retain(|job| job.whose != whose.whose);
}
