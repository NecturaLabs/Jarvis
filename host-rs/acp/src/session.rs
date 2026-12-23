//! One session: its agents, the request it answers, and what waits to be shown in it.

use std::sync::{
    Arc, Mutex, MutexGuard,
    atomic::{AtomicBool, Ordering},
};

use crate::{
    Agent, Announcement, Delivery,
    latch::{Latch, lock},
    said::{LIMITS, SAID, say},
};

const MOST_NOTES: usize = LIMITS.at("announcements").whole();
const REMINDER: &str = "reminder";
const REMINDER_LABEL: &str = "Reminder: ";

/// The words of an announcement after Jarvis's name. A reminder that is on time loses its label there.
pub fn written(item: &Announcement) -> &str {
    let words = item.words.as_str();
    let rest = words.strip_prefix(REMINDER_LABEL);
    let rest = rest.filter(|_| item.kind == REMINDER);
    let rest = rest.map(jarvis_settings::words::strip);
    rest.filter(|rest| !rest.is_empty()).unwrap_or(words)
}

/// An announcement that waits for the next reply.
#[derive(Clone)]
pub enum Note {
    Heard(Arc<Announcement>),
    /// It came as a prompt while a reply was written. A push that ends now does not take this one away.
    Sent(Delivery),
}

impl Note {
    pub fn key(&self) -> (i64, i64) {
        match self {
            Self::Heard(item) => (item.id, item.at as i64),
            Self::Sent(item) => (item.id, item.at),
        }
    }

    pub fn words(&self) -> &str {
        match self {
            Self::Heard(item) => written(item),
            Self::Sent(item) => &item.words,
        }
    }

    pub fn line(&self) -> String {
        say(SAID.at("announced"), &[("words", self.words())])
    }
}

/// One request, answered within the prompt that began it.
#[derive(Default)]
pub struct Run {
    pub cancel: Latch,
    pub finished: Latch,
    pub written: Mutex<Written>,
}

/// What was written of its reply.
#[derive(Default)]
pub struct Written {
    /// The draft as it was last.
    pub draft: String,
    /// Everything.
    pub total: String,
}

pub struct Session {
    pub id: String,
    /// The project folder it was opened in, or "".
    pub folder: String,
    /// Looked at under the writer's lock, so that nothing of it follows an answer that came after.
    pub is_closed: AtomicBool,
    /// A lock of its own, held for a moment and never while something is written: a stop waits for
    /// nobody, and an agent that forgets while `state` is held tells of its list of tasks.
    now: Mutex<Now>,
    state: Mutex<State>,
}

#[derive(Default)]
struct Now {
    /// Begun and released only with `state` held.
    run: Option<Arc<Run>>,
    /// How often the app stopped the session.
    stops: u64,
}

pub struct State {
    pub mode: String,
    pub effort: String,
    /// By mode. The one of `mode` is among them.
    pub agents: Vec<(String, Arc<dyn Agent>)>,
    pub notes: Vec<Note>,
    /// When its memory last matched the kept files, in seconds since 1970.
    pub synced: f64,
    /// The last `/clear` that waits for a stopped request.
    pub clearing: Option<Arc<Latch>>,
    /// Prompts, `/clear` too, that wait for a stopped request.
    pub waiting: usize,
}

impl State {
    pub fn agent(&self) -> Option<Arc<dyn Agent>> {
        self.agent_of(&self.mode)
    }

    pub fn agent_of(&self, mode: &str) -> Option<Arc<dyn Agent>> {
        let mut agents = self.agents.iter();
        let found = agents.find(|(name, _)| name == mode)?;
        Some(Arc::clone(&found.1))
    }

    /// Keeps a note for the next reply, in the place of the one it is a copy of.
    pub fn keep(&mut self, note: Note) {
        let mut notes = self.notes.iter_mut();
        match notes.find(|kept| kept.key() == note.key()) {
            Some(kept) => *kept = note,
            None => self.notes.push(note),
        }
        if self.notes.len() > MOST_NOTES {
            self.notes.remove(0);
        }
    }

    pub fn drop_note(&mut self, key: (i64, i64)) {
        self.notes.retain(|note| note.key() != key);
    }
}

impl Session {
    pub fn new(id: String, folder: String, state: State) -> Self {
        Self {
            id,
            folder,
            is_closed: AtomicBool::new(false),
            now: Mutex::default(),
            state: Mutex::new(state),
        }
    }

    pub fn state(&self) -> MutexGuard<'_, State> {
        lock(&self.state)
    }

    pub fn run(&self) -> Option<Arc<Run>> {
        lock(&self.now).run.clone()
    }

    pub fn stops(&self) -> u64 {
        lock(&self.now).stops
    }

    /// Begins a request, unless the session was stopped since it had been stopped so often.
    pub fn begin(&self, stops: u64) -> Option<Arc<Run>> {
        let mut now = lock(&self.now);
        if now.stops != stops {
            return None;
        }
        let run = Arc::<Run>::default();
        now.run = Some(Arc::clone(&run));
        Some(run)
    }

    /// Stops its request, and those that wait.
    pub fn stop(&self) {
        let mut now = lock(&self.now);
        now.stops += 1;
        if let Some(run) = &now.run {
            run.cancel.set();
        }
    }

    pub fn is_closed(&self) -> bool {
        self.is_closed.load(Ordering::Acquire)
    }

    /// The request is over, and the next may begin.
    pub fn release(&self, run: &Arc<Run>) {
        let state = self.state();
        lock(&self.now).run.take_if(|now| Arc::ptr_eq(now, run));
        drop(state);
        run.finished.set();
    }
}
