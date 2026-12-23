//! Which processes and windows a request was shown under numbers (`pc/processes.py`, `pc/windows.py`): only
//! such a one is stopped or changed, and only once the model has read its line.

use std::{
    collections::HashMap,
    sync::{Arc, LazyLock, Mutex, MutexGuard, PoisonError},
};

use jarvis_engine::inert;
use jarvis_program::words::fill;
use serde_json::{Value, json};

use crate::tool::{Asked, Failed, How, Moment, Once};

pub static FACTS: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/processes.json")).expect("its facts")
});

pub fn say(what: &str, with: &[(&str, &str)]) -> String {
    fill(
        FACTS["said"]["stop"][what].as_str().unwrap_or_default(),
        with,
    )
}

/// A process as it was shown.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Shown {
    pub program: String,
    pub started: u64,
    /// The title it was found by, when nothing else of it has the name.
    pub title: String,
}

/// What one request was shown under numbers, for the groups of a conversation.
pub struct Listed<T = Shown>(Mutex<Known<T>>);

struct Known<T> {
    /// Tells one request from another.
    request: Option<Arc<Once>>,
    shown: HashMap<u64, T>,
    /// The message whose call listed some last.
    message: u64,
    /// The lines of each call that the model has not got yet, by its arguments.
    lines: Vec<(Value, Vec<(u64, String)>)>,
}

/// Why a number stands for nothing.
#[derive(Debug, PartialEq, Eq)]
pub enum Unseen {
    /// The request was not shown it.
    Unlisted,
    /// The model wrote the call before it read the list.
    Unread,
}

impl<T> Default for Known<T> {
    fn default() -> Self {
        Self {
            request: None,
            shown: HashMap::new(),
            message: 0,
            lines: Vec::new(),
        }
    }
}

impl<T> Default for Listed<T> {
    fn default() -> Self {
        Self(Mutex::default())
    }
}

impl<T: Clone> Listed<T> {
    /// What is known, of this request alone.
    fn of(&self, moment: &Moment) -> MutexGuard<'_, Known<T>> {
        let mut known = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        let is_same = known
            .request
            .as_ref()
            .is_some_and(|one| Arc::ptr_eq(one, &moment.once));
        if !is_same {
            *known = Known {
                request: Some(moment.once.clone()),
                ..Known::default()
            };
        }
        known
    }

    /// Keeps what a call found: each with its number and its line in the list. With `is_all` the
    /// numbers of a list before it mean nothing any more.
    pub fn keep(
        &self,
        asked: &Asked<'_>,
        found: impl Iterator<Item = (u64, T, String)>,
        is_all: bool,
    ) {
        let mut known = self.of(asked.moment);
        known.message = asked.moment.message;
        if is_all {
            known.shown.clear();
            known.lines.iter_mut().for_each(|(_, lines)| lines.clear());
        }
        let mut lines = Vec::new();
        for (number, shown, line) in found {
            known.shown.insert(number, shown);
            lines.push((number, format!("\n{}", inert(&line))));
        }
        known.lines.push((json!(asked.args), lines));
    }

    /// Forgets those of a call whose line was cut from what the model reads.
    pub fn was_read(&self, asked: &Asked<'_>, read: &str) {
        let mut known = self.of(asked.moment);
        let args = json!(asked.args);
        let Some(at) = known.lines.iter().position(|(of, _)| *of == args) else {
            return;
        };
        for (number, line) in known.lines.remove(at).1 {
            if !read.contains(&line) {
                known.shown.remove(&number);
            }
        }
    }

    /// What this request was shown under a number. One that it was not, or whose list the model wrote
    /// this call beside, is a guess.
    pub fn seen(&self, moment: &Moment, number: u64) -> Result<T, Unseen> {
        let known = self.of(moment);
        let shown = known.shown.get(&number).ok_or(Unseen::Unlisted)?;
        let has_unread = known
            .lines
            .iter()
            .any(|(_, lines)| lines.iter().any(|(of, _)| *of == number));
        if has_unread || moment.message <= known.message {
            return Err(Unseen::Unread);
        }
        Ok(shown.clone())
    }
}

impl Listed {
    /// Keeps the processes that a call found.
    pub fn add(&self, asked: &Asked<'_>, found: &Value) {
        let found = found.as_array().into_iter().flatten().filter_map(|one| {
            let text = |name: &str| one[name].as_str().unwrap_or_default().to_owned();
            let shown = Shown {
                program: text("program"),
                started: one["started"].as_u64()?,
                title: text("title"),
            };
            Some((one["pid"].as_u64()?, shown, text("row")))
        });
        self.keep(asked, found, false);
    }

    /// The process with this number as this request was shown it. `verb` is what is to be done with it.
    pub fn get(&self, moment: &Moment, pid: u64, verb: &str) -> Result<Shown, Failed> {
        self.seen(moment, pid).map_err(|unseen| {
            let with = [("pid", &*pid.to_string()), ("verb", verb)];
            let what = match unseen {
                Unseen::Unlisted => "unlisted",
                Unseen::Unread => "unread",
            };
            Failed::new(How::Failed, say(what, &with))
        })
    }
}
