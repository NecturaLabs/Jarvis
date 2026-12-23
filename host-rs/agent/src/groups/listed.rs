//! Which processes a request was shown (`pc/processes.py`): only such a one is stopped or watched, and
//! only once the model has read its line.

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

/// Those that one request was shown, for the groups of a conversation.
#[derive(Default)]
pub struct Listed(Mutex<Known>);

#[derive(Default)]
struct Known {
    /// Tells one request from another.
    request: Option<Arc<Once>>,
    shown: HashMap<u64, Shown>,
    /// The message whose call listed some last.
    message: u64,
    /// The lines of each call that the model has not got yet, by its arguments.
    lines: Vec<(Value, Vec<(u64, String)>)>,
}

impl Listed {
    /// What is known, of this request alone.
    fn of(&self, moment: &Moment) -> MutexGuard<'_, Known> {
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

    /// Keeps what a call found.
    pub fn add(&self, asked: &Asked<'_>, found: &Value) {
        let mut known = self.of(asked.moment);
        known.message = asked.moment.message;
        let mut lines = Vec::new();
        for one in found.as_array().into_iter().flatten() {
            let text = |name: &str| one[name].as_str().unwrap_or_default();
            let (Some(pid), Some(started)) = (one["pid"].as_u64(), one["started"].as_u64()) else {
                continue;
            };
            let shown = Shown {
                program: text("program").into(),
                started,
                title: text("title").into(),
            };
            known.shown.insert(pid, shown);
            lines.push((pid, format!("\n{}", inert(text("row")))));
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
        for (pid, line) in known.lines.remove(at).1 {
            if !read.contains(&line) {
                known.shown.remove(&pid);
            }
        }
    }

    /// The process with this number as this request was shown it. One that was not, or whose list the
    /// model wrote this call beside, is a guess. `verb` is what is to be done with it.
    pub fn get(&self, moment: &Moment, pid: u64, verb: &str) -> Result<Shown, Failed> {
        let known = self.of(moment);
        let Some(shown) = known.shown.get(&pid) else {
            let with = [("pid", &*pid.to_string()), ("verb", verb)];
            return Err(Failed::new(How::Failed, say("unlisted", &with)));
        };
        let has_unread = known
            .lines
            .iter()
            .any(|(_, lines)| lines.iter().any(|(of, _)| *of == pid));
        if has_unread || moment.message <= known.message {
            return Err(Failed::new(How::Failed, say("unread", &[])));
        }
        Ok(shown.clone())
    }
}
