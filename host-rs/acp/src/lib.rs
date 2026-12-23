//! Jarvis as an agent of the Agent Client Protocol: JSON-RPC 2.0, one message a line, on standard
//! input and output (ADR 0023). `jarvis_host/acp.py` speaks the same.
//!
//! This holds the protocol: the handshake, sessions, prompts, what a reply is shown as, stops, limits,
//! and the announcements a session shows. Who answers a prompt is behind [`Agents`] and [`Agent`], where
//! the announcements come from behind [`News`], and how one gets into a thread of T3 Code behind
//! [`Pushes`].

mod blocks;
mod feed;
mod latch;
mod prompt;
mod reply;
mod said;
mod server;
mod session;
mod stdio;
mod steps;
mod store;
mod t3;
#[cfg(test)]
mod tests;
mod wire;

use std::{collections::BTreeSet, io, path::Path, sync::Arc};

use jarvis_contracts::{Json, LIMITS};
use serde_json::Value;

pub use feed::Service;
pub use reply::Reply;
pub use server::{Connection, Limits, Setup};
pub use stdio::claim;
pub use steps::{Pace, Progress};
pub use t3::{T3, providers};

const EDITOR: Json = LIMITS.at("editor");

/// One of Jarvis's modes, as an app lists it among the models.
#[derive(Clone, Debug)]
pub struct Mode {
    pub id: String,
    /// The name of the model that serves it.
    pub name: String,
    /// What it is for.
    pub about: String,
    /// The thinking effort it starts with.
    pub effort: String,
}

/// A picture that was checked and written anew.
#[derive(Clone, Debug)]
pub struct Picture {
    pub name: String,
    pub mime: String,
    pub bytes: Vec<u8>,
    pub width: u32,
    pub height: u32,
}

/// Why a session has no agent.
#[derive(Clone, Debug)]
pub enum Unmade {
    /// What the user is told, with what helps.
    Because(String),
    Failed,
}

/// Makes the agents of the sessions, and keeps the log.
pub trait Agents: Send + Sync {
    /// The agent of a session in a mode; the mode is "" where none is offered.
    fn open(&self, session: &str, mode: &str) -> Result<Arc<dyn Agent>, Unmade>;
    /// Checks a picture of a prompt. The error is said to the user as it is, and "" when the reader
    /// itself failed.
    fn picture(&self, bytes: Vec<u8>, name: &str) -> Result<Picture, String>;
    /// Writes an event of the audit log. `event` holds its name and no words of anybody.
    fn audit(&self, event: Value);
}

/// Who hears of each change of an agent's list of tasks.
pub type Planned = Arc<dyn Fn(&[Task]) + Send + Sync>;

/// One conversation. A session has one for each mode it was in.
pub trait Agent: Send + Sync {
    /// Answers a request, which is the user's own typed words. The pictures are not their words. The
    /// error names the kind of failure, never what it was about.
    fn answer(
        &self,
        words: &str,
        pictures: &[Picture],
        reply: &Reply<'_>,
    ) -> Result<String, String>;
    /// Thinks at this effort from the next request on.
    fn set_effort(&self, effort: &str);
    /// The project folder its session was opened in.
    fn set_folder(&self, folder: &str);
    /// Tells `planned` the whole list of tasks after each change.
    fn follow(&self, planned: Planned);
    /// Writes the conversation to a private file.
    fn save(&self, file: &Path) -> io::Result<()>;
    /// Goes on from a conversation that `save` wrote, if there is one.
    fn load(&self, file: &Path);
    /// What it remembers, oldest first: each request and its reply.
    fn history(&self) -> Vec<(String, String)>;
    fn forget(&self);
}

/// A task of an agent's list.
#[derive(Clone, Debug)]
pub struct Task {
    pub content: String,
    /// One of `todo_status` in `contracts/choices.json`.
    pub status: String,
}

/// A line the running Jarvis said by itself, such as a reminder.
#[derive(Clone, Debug, PartialEq)]
pub struct Announcement {
    pub id: i64,
    /// Seconds since 1970.
    pub at: f64,
    pub kind: String,
    pub words: String,
}

/// An announcement that came back from T3 Code with a tag that only Jarvis can make.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Delivery {
    pub id: i64,
    pub at: i64,
    pub words: String,
}

/// Where the announcements come from.
pub trait News: Send + Sync {
    /// Follows them from now on. `None` when no Jarvis runs that has any.
    fn follow(&self) -> io::Result<Option<Box<dyn Feed>>>;
}

pub trait Feed: Send {
    /// The next one, however long that takes. `None` at the end.
    fn next(&mut self) -> Option<Announcement>;
    /// What ends it from another thread, also while `next` waits.
    fn closer(&self) -> Box<dyn Fn() + Send + Sync>;
}

/// Sends an announcement into the app's own threads, and knows its own messages.
pub trait Pushes: Send + Sync {
    /// Sends it for each of these project folders. Gives those it was sent for.
    fn push(
        &self,
        item: &Announcement,
        projects: &BTreeSet<String>,
    ) -> io::Result<BTreeSet<String>>;
    /// Whether a prompt begins as a message of this does, with a right tag or not.
    fn is_marked(&self, prompt: &str) -> bool;
    /// The announcement, when a prompt is a message that this made.
    fn verified(&self, prompt: &str) -> Option<Delivery>;
}
