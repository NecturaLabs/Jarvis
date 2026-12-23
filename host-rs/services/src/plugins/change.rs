//! What a download or an update did to one repository, for people and for the audit log.

use jiff::Timestamp;
use serde_json::{Map, Value};

use super::{KNOWS, fields, say, start_of};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Action {
    Downloaded,
    Updated,
    /// There is nothing newer.
    Current,
    /// A newer commit waits.
    Held,
    Failed,
}

impl Action {
    pub fn name(self) -> &'static str {
        match self {
            Self::Downloaded => "downloaded",
            Self::Updated => "updated",
            Self::Current => "current",
            Self::Held => "held",
            Self::Failed => "failed",
        }
    }
}

#[derive(Clone, Debug)]
pub struct Change {
    /// What `jarvisctl plugins` calls the repository.
    pub name: String,
    pub action: Action,
    pub before: String,
    pub after: String,
    pub error: String,
    pub delta: Delta,
    /// When a commit that is held may be used.
    pub until: f64,
    /// Whether the last run said the same of one that is held.
    pub repeat: bool,
}

/// What differs between two commits of a repository.
#[derive(Clone, Debug, Default)]
pub struct Delta {
    pub files: Vec<String>,
    /// Those that are read as guides.
    pub guides: Vec<String>,
    /// The repositories that its marketplace did not name before.
    pub sources: Vec<String>,
}

impl Change {
    pub fn of(name: &str, action: Action, before: &str, after: &str) -> Self {
        Self {
            name: name.to_owned(),
            action,
            before: before.to_owned(),
            after: after.to_owned(),
            error: String::new(),
            delta: Delta::default(),
            until: 0.0,
            repeat: false,
        }
    }

    pub fn failed(name: &str, why: String) -> Self {
        Self {
            error: why,
            ..Self::of(name, Action::Failed, "", "")
        }
    }

    /// The line that people read.
    pub fn line(&self) -> String {
        let (name, after) = (&*self.name, start_of(&self.after));
        let about = match self.action {
            Action::Updated => {
                let sources = self.delta.sources.join(", ");
                let names = match sources.is_empty() {
                    true => String::new(),
                    false => say("names", &[("sources", &sources)]),
                };
                let before = start_of(&self.before);
                let about = [("name", name), ("before", before), ("after", after)];
                return say("updated", &[&about[..], &[("names", &names)]].concat());
            }
            Action::Held => {
                let what = match self.before.is_empty() {
                    true => "held_first",
                    false => "held_new",
                };
                let (what, until) = (say(what, &[]), when(self.until));
                let about = [("name", name), ("after", after)];
                let more = [("what", &*what), ("until", &until)];
                return say("held", &[about, more].concat());
            }
            Action::Failed => ("why", &*self.error),
            Action::Downloaded | Action::Current => ("after", after),
        };
        say(self.action.name(), &[("name", name), about])
    }

    /// The event of the audit log.
    pub(super) fn event(&self) -> Map<String, Value> {
        let mut event = fields(&[
            ("name", &self.name),
            ("result", self.action.name()),
            ("before", &self.before),
            ("after", &self.after),
            ("error", &self.error),
        ]);
        if self.action == Action::Updated {
            let most = KNOWS.limits.audited_files;
            let first = |all: &[String]| Value::from(&all[..all.len().min(most)]);
            let Delta {
                files,
                guides,
                sources,
            } = &self.delta;
            event.insert("files".into(), first(files));
            event.insert("files_total".into(), files.len().into());
            event.insert("skill_files".into(), first(guides));
            event.insert("new_sources".into(), first(sources));
        }
        if self.action == Action::Held {
            event.insert("until".into(), when(self.until).into());
        }
        event
    }
}

/// A time in seconds, for people.
pub fn when(at: f64) -> String {
    let at = Timestamp::from_microsecond((at * 1e6).round_ties_even() as i64).unwrap_or_default();
    at.strftime("%Y-%m-%d %H:%M UTC").to_string()
}
