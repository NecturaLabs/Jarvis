//! The line to the server: what it sends while calls run, what it is asked, and what is said to it.

use std::{
    collections::{HashMap, HashSet},
    io::{BufRead, Write},
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        mpsc::{Receiver, RecvTimeoutError, Sender, channel},
    },
    thread,
    time::Duration,
};

use jarvis_contracts::TEXTS;
use jarvis_gate::web::UNFINISHED;
use jarvis_system::scope::Stop;
use serde_json::{Value, json};

use super::{record::Scoped, refused::No};
use jarvis_agent::tool::stopped;

/// The server ends a program that it has not heard from for a minute.
const ALIVE: Duration = Duration::from_secs(10);
/// How often who waits for a video looks whether its call was stopped.
const LOOK: Duration = Duration::from_millis(500);
/// Why an address may not be reached that the server said nothing of.
const NO_WEB: &str = TEXTS.at("filter").at("no_web").words();

fn lock<T>(held: &Mutex<T>) -> MutexGuard<'_, T> {
    held.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The calls that run, and those that were withdrawn, also before they began.
#[derive(Default)]
struct Calls {
    live: HashMap<String, Stop>,
    withdrawn: HashSet<String>,
}

pub struct Inbox {
    out: Mutex<Box<dyn Write + Send>>,
    /// Set when the request is to end.
    stop: Stop,
    calls: Mutex<Calls>,
    /// The answers to questions. Who holds it asks: one question at a time.
    answers: Mutex<Receiver<Value>>,
    /// The answers about videos, and how many were asked for.
    videos: Mutex<(Receiver<Value>, u64)>,
}

/// Where the thread that reads puts what it hears. The others hear that it is gone once this is dropped.
struct Hears {
    inbox: Arc<Inbox>,
    answers: Sender<Value>,
    videos: Sender<Value>,
    rest: Sender<Value>,
}

impl Drop for Hears {
    fn drop(&mut self) {
        self.inbox.stop.set();
    }
}

impl Inbox {
    /// Reads the server's lines on a thread of its own, and hands on what no question or running call
    /// waits for. That ends with the server's input, or with a line that is none.
    pub fn listen(
        lines: impl BufRead + Send + 'static,
        out: impl Write + Send + 'static,
    ) -> (Arc<Self>, Receiver<Value>) {
        let (answers, answered) = channel();
        let (videos, watched) = channel();
        let (rest, calls) = channel();
        let inbox = Arc::new(Self {
            out: Mutex::new(Box::new(out)),
            stop: Stop::default(),
            calls: Mutex::default(),
            answers: Mutex::new(answered),
            videos: Mutex::new((watched, 0)),
        });
        let hears = Hears {
            inbox: inbox.clone(),
            answers,
            videos,
            rest,
        };
        thread::spawn(move || {
            for line in lines.lines() {
                let line = line.ok().and_then(|line| serde_json::from_str(&line).ok());
                if line.and_then(|line| hears.sort(line)).is_none() {
                    break;
                }
            }
        });
        (inbox, calls)
    }

    /// Says one line. Without a server to hear it the request is over.
    pub fn say(&self, line: &Value) {
        let mut out = lock(&self.out);
        if writeln!(out, "{line}").and_then(|()| out.flush()).is_err() {
            self.stop.set();
        }
    }

    /// Says now and then that this program still runs.
    pub fn beat(self: &Arc<Self>) {
        let inbox = Arc::downgrade(self);
        thread::spawn(move || {
            loop {
                thread::sleep(ALIVE);
                let Some(inbox) = inbox.upgrade() else {
                    return;
                };
                inbox.say(&json!({"alive": 1}));
            }
        });
    }

    /// Ends all calls of the request.
    pub fn end(&self) {
        self.stop.set();
    }

    /// What stops a call that is about to be decided: the request's end, or its own.
    pub fn stop_of(&self, call: &str) -> Stop {
        let mut calls = lock(&self.calls);
        let stop = self.stop.within();
        if calls.withdrawn.contains(call) {
            stop.set();
        }
        calls.live.insert(call.into(), stop.clone());
        stop
    }

    pub fn ended(&self, call: &str) {
        lock(&self.calls).live.remove(call);
    }

    // --- questions ------------------------------------------------------------------------------

    /// Asks the server. An error: the request ended first.
    fn ask(&self, question: &Value) -> Result<Value, No> {
        let answers = lock(&self.answers);
        self.say(question);
        answers.recv().map_err(|_| stopped().into())
    }

    /// Why each address may not be reached, "" for one that may.
    pub fn leaves(&self, addresses: &[String]) -> Vec<String> {
        let answer = self.ask(&json!({"leaves": addresses})).unwrap_or_default();
        let whys = answer["left"]
            .as_array()
            .filter(|whys| whys.len() == addresses.len());
        let Some(whys) = whys else {
            return vec![NO_WEB.into(); addresses.len()];
        };
        let whys = whys
            .iter()
            .map(|why| why.as_str().unwrap_or(NO_WEB).to_owned());
        whys.collect()
    }

    /// What the user's words allow, which the server judges for both sides.
    pub fn scope(&self) -> Result<Scoped, No> {
        let mut answer = self.ask(&json!({"scope": 1}))?;
        let label = answer["scoped"]["label"].as_str().unwrap_or(UNFINISHED);
        let mut scoped = Scoped {
            label: label.into(),
            task: Default::default(),
        };
        let task = answer["scoped"]["task"].as_object_mut();
        for (key, value) in task.into_iter().flatten() {
            if let Some(value) = value.as_str() {
                scoped.task.set(key, value);
            }
        }
        Ok(scoped)
    }

    /// Whether a reply is of finished work.
    pub fn verify(&self, reply: &str) -> bool {
        let answer = self.ask(&json!({"verify": reply}));
        answer.is_ok_and(|answer| answer["verified"] == true)
    }

    /// Has the server watch a video. None: no answer comes, or nobody waits for one any more.
    pub fn watch(&self, mut call: Value, stop: &Stop) -> Option<Value> {
        let mut videos = lock(&self.videos);
        videos.1 += 1;
        let number = videos.1;
        call["id"] = number.into();
        self.say(&json!({"watch": call}));
        while !stop.is_set() {
            match videos.0.recv_timeout(LOOK) {
                // An answer to a call that was given up before is not this one's.
                Ok(answer) if answer["id"] == number => return Some(answer),
                Ok(answer) if answer.is_null() => return None,
                Ok(_) | Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return None,
            }
        }
        None
    }
}

impl Hears {
    fn sort(&self, mut line: Value) -> Option<()> {
        let has = |name: &str| line.get(name).is_some();
        if has("watched") {
            return self.videos.send(line["watched"].take()).ok();
        }
        if line["stop"] == true {
            self.inbox.stop.set();
            return Some(());
        }
        if let Some(call) = line["cancel"].as_str() {
            let mut calls = lock(&self.inbox.calls);
            if let Some(stop) = calls.live.get(call) {
                stop.set();
            }
            calls.withdrawn.insert(call.into());
            return Some(());
        }
        let is_answer = ["scoped", "verified", "left"].into_iter().any(has);
        let to = if is_answer { &self.answers } else { &self.rest };
        line.is_object().then(|| to.send(line).ok())?
    }
}
