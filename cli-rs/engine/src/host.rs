//! What the engine needs from the program around it. The engine never opens a connection, a file or
//! a window itself: it asks through these traits.
use crate::{Conversation, SearchLimits, Settings};
use anyhow::Result;
use serde_json::Value;
use std::{
    any::Any,
    path::PathBuf,
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

/// All the traits together, with the settings and whether the request may still run.
pub trait Host: Model + Tools + Workspace + Store + Clock {
    /// Read again whenever it matters, so a changed setting counts at once.
    fn settings(&self) -> Settings;
    /// Whether the sign-in, the project's trust and the saved chat are still the ones the request
    /// began with. The engine asks before each step and every tool.
    fn active(&self) -> bool;
}

/// A turn of the model.
pub trait Model {
    /// Ask for one reply. What `delta` receives is a draft until the whole reply is back.
    fn complete(
        &self,
        body: Value,
        cancel: &AtomicBool,
        delta: &mut dyn FnMut(Value),
        timeout: Duration,
    ) -> Result<Value, ModelError>;
}

#[derive(Debug)]
pub struct ModelError {
    /// Why the same call can be made again, in words for the user.
    pub passing: Option<&'static str>,
    /// The model is there but serves another request.
    pub busy: bool,
    /// The user's words came first (`Interaction::steering`), so nobody waits for this reply.
    pub steered: bool,
    pub error: anyhow::Error,
}

/// One tool call that passed the engine's own checks.
pub struct Call<'a> {
    pub name: &'a str,
    pub args: &'a Value,
    /// Text the user did not write that this request has read. The program refuses a local action
    /// whose target comes from it.
    pub outside: &'a [String],
    /// Ask about this one even where edits are automatic.
    pub reviewed: bool,
    /// The mode answers permission questions with yes.
    pub automatic: bool,
    /// It was among the last calls given to `Tools::ahead`.
    pub early: bool,
}

/// What runs the tools. It checks its own boundaries before it acts, and after every answer to
/// `approve` once more whether the request is active, not cancelled and still has the same target.
pub trait Tools {
    /// Whether this computer can run a tool that needs a helper program.
    fn available(&self, name: &str) -> bool;
    fn execute(
        &mut self,
        call: Call<'_>,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value>;
    /// Which of the model's calls the next work is for, by the model's name of it. "" for work that the
    /// engine does by itself.
    fn begins(&mut self, _call: &str) {}
    /// Look-ups that `execute` is asked for next, in this order, each with the model's name of the call.
    /// A program that can begin all of them at once does.
    fn ahead(&mut self, _calls: &[(&str, Call<'_>)]) {}
    /// The arguments in the start of a call that the length limit cut, if that start can stand alone.
    fn whole_part(&self, _name: &str, _arguments: &str) -> Option<Value> {
        None
    }
    /// A command of this request built this file, so a preview may open it.
    fn built(&mut self, output: &str);
    /// Read a web page. The searches it may fall back on count towards the request's limit.
    fn read_page(
        &mut self,
        args: &Value,
        cancel: &AtomicBool,
        searches: &mut SearchLimits,
    ) -> Value;
    /// The address and text of the first `count` pages a search listed.
    fn read_results(
        &self,
        found: &str,
        query: &str,
        count: usize,
        cancel: &AtomicBool,
    ) -> Vec<(String, String)>;
}

/// The project folder and what its tools know about the request in progress.
pub trait Workspace {
    /// Whether this chat was opened with access to the project.
    fn access(&self) -> bool;
    /// Whether the project may still be used now.
    fn allowed(&self) -> bool;
    /// Also forgets what was read and approved so far.
    fn set_mode(&mut self, mode: &str);

    fn begin_turn(&mut self);
    /// The user's own words: the request, and what they add while it runs.
    fn user_words(&mut self, words: &str);
    /// A text the model reads that no tool here returned, such as an attached file: it is a source
    /// for sums.
    fn also_read(&mut self, _text: &str) {}
    fn begin_message(&mut self);
    /// How long a command is waited for unless it says otherwise, and how long at most.
    fn set_timeout(&mut self, command: Duration, longest: Duration);
    /// What happened beside the request since the last look, such as the end of a command in the
    /// background. It is data, never the user's words.
    fn notices(&mut self) -> Vec<String> {
        vec![]
    }
    /// The same file may be read again, after new words or a summary.
    fn revisit_inspections(&mut self);
    fn finish_turn(&mut self, interrupted: bool) -> Result<()>;
    /// What was refused in this request, for a checkpoint to keep.
    fn refusals(&self) -> Value {
        Value::Null
    }
    fn restore_refusals(&mut self, _saved: &Value) {}
    /// The request goes on after a restart, which is not a cancel. `recovering` says whether the
    /// request before it was cancelled.
    fn go_on(&mut self, _recovering: bool) {}

    fn edit_denied(&self) -> bool;
    fn commands_blocked(&self) -> bool;
    /// Whether the mode lifts the limits on repeating this tool.
    fn unrestricted(&self, name: &str) -> bool;
    /// Whether the same call of this tool may be made again: to look once more, or to run a command a
    /// second time. The model knows why. One that brings nothing new over and over ends the work.
    fn repeats(&self, _name: &str) -> bool {
        false
    }
    /// Whether a command does nothing but change files, so the edit mode covers it.
    fn automatic_file_command(&self, args: &Value) -> bool;
    /// Whether this value appears in text the user did not write.
    fn named_outside(&self, value: &str, outside: &[String]) -> bool;
    /// Whether the user said the numbers and choices of this call, or one of `before` was the same.
    fn said(&self, _args: &Value, _before: &[Value]) -> bool {
        false
    }
    /// Whether at least half the words of this text are the user's.
    fn mostly_said(&self, _text: &str) -> bool {
        false
    }
    fn document_allowed(&self, args: &Value, outside: &[String]) -> bool;
    fn starts_project(&self, path: &str) -> bool;
    /// Whether the project that this file belongs to has a linter set up.
    fn has_linter(&self, _path: &str) -> bool {
        false
    }
    /// One name for a file, however its path is written.
    fn revision_key(&self, path: &str) -> Option<String>;
    /// Whether a file that was read now holds something else, so that it may be read again.
    fn reads_anew(&mut self, _path: &str) -> bool {
        false
    }
    /// The arguments as the user sees them.
    fn shown_args(&self, args: &Value) -> Value;

    fn recovery(&self) -> Value;
    fn interrupted_changes(&self) -> String;
    /// The program's own words to open the instructions with, in place of the engine's.
    fn opening(&self) -> Option<String> {
        None
    }
    /// What to know of this PC before looking for something on it or running a command there.
    fn this_pc(&self) -> String {
        String::new()
    }
    /// The user's own instruction files.
    fn preferences(&self) -> Value;
    fn saved_notes(&self) -> String;
    /// `seen` is text the user did not write, which no note may repeat.
    fn remember(&mut self, args: &Value, seen: &[String]) -> Value;

    /// Whether there is a private folder for temporary files.
    fn has_scratch(&self) -> bool;
    /// Copy an attachment there for the tools. Returns its name.
    fn stage_attachment(&self, original: &Original) -> Option<String>;
    /// Keep a long result there, so the model can read the rest.
    fn persist_output(&self, call: &str, text: &str) -> Option<PathBuf>;
}

/// Where the chat and the audit log are kept.
pub trait Store {
    fn conversation(&self) -> &Conversation;
    fn conversation_mut(&mut self) -> &mut Conversation;
    /// Whether the saved chat is still there.
    fn retained(&self) -> bool;
    /// Fails when another program changed the saved chat.
    fn verify_revision(&self) -> Result<()>;
    fn save(&mut self) -> Result<()>;
    /// Save the turn just added, with what was attached to it. If nothing was written, the turn is
    /// taken out again.
    fn save_turn(&mut self, media: &[Original]) -> Result<()>;
    /// The running request, for another process to take up. Only with `Abilities::checkpoints`.
    fn checkpoint(&mut self, _state: Value) {}
    /// Held while a chat is summarized, so only one program does it.
    fn compact_lease(&self) -> Result<Box<dyn Any>>;
    /// Whether summarizing exactly this was not tried before.
    fn check_compaction_claim(&self, input: &str) -> Result<bool>;
    fn record_compaction_attempt(&self, input: &str) -> Result<()>;
    fn backup_for_compaction(&self) -> Result<()>;
    /// One event for each decision about a tool.
    fn audit(&self, event: &Value) -> Result<()>;
}

/// The time the engine decides by.
pub trait Clock {
    fn instant(&self) -> Instant {
        Instant::now()
    }
    /// Seconds since 1970, as a chat saves them.
    fn now(&self) -> f64 {
        crate::conversation::now()
    }
    /// The day and date where the user is, such as "Tuesday, 2026-12-22".
    fn today(&self) -> String {
        jiff::Timestamp::now()
            .to_zoned_datetime(jiff::tz::TimeZone::system())
            .strftime("%A, %Y-%m-%d")
            .to_string()
    }
    /// How long the request waited for something that is not its own work: the model to load or to
    /// end what it does for others, and an answer to be heard. That does not count as its time.
    fn waited(&self) -> Duration {
        Duration::ZERO
    }
    fn sleep(&self, length: Duration) {
        std::thread::sleep(length);
    }
    /// How long to wait before the model is asked again: half a second, doubled each time up to
    /// 32 seconds.
    fn retry_pause(&self, tries: u32) -> Duration {
        Duration::from_millis(500) * (1 << tries.min(6))
    }
}

/// Where the engine reports what it does, and where the user answers it.
pub trait Interaction {
    fn emit(&mut self, event: Value);
    fn approve(&mut self, request: Value) -> String;
    fn settling(&mut self, _active: bool) {}
    /// What the user added since the last look.
    fn steer(&mut self) -> Vec<Steer> {
        vec![]
    }
    /// Whether there is something of that kind to take. With `Abilities::speaks` it goes before
    /// everything that has not begun.
    fn steering(&self) -> bool {
        false
    }
    /// Wait until the answer was heard to its end, or until the user spoke over it. Returns what
    /// was heard of it if the user stopped it there.
    fn heard_out(&mut self) -> Option<String> {
        None
    }
    /// Whether a stopped request can go back into the message box. Never while more messages
    /// wait: they go out next.
    fn takes_back(&mut self) -> bool {
        false
    }
}

/// Whose words join a request.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Origin {
    #[default]
    User,
    /// Heard in what the computer plays. They join only a request that such words began, until
    /// the user takes it over with words of their own.
    PcAudio,
    /// The program's own, such as what the user picked from a list.
    Own,
}

/// Words that join the request while it runs.
#[derive(Clone, Debug, Default, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Steer {
    pub text: String,
    /// What was heard of the answer they were said over. No checkpoint holds it.
    #[serde(skip_serializing)]
    pub heard: String,
    pub origin: Origin,
    /// Whose words were heard, as the model reads it before them.
    pub note: String,
    /// The user lets words heard there name what the request acts on. The other side still
    /// decides on every action.
    pub granted: bool,
    /// What the user said themselves in words of the program's own.
    pub typed: String,
    /// The program's own words came with text from outside.
    pub outside: bool,
}
/// A list of them, in which a plain string is the user's.
pub fn steers<'de, D: serde::Deserializer<'de>>(
    list: D,
) -> std::result::Result<Vec<Steer>, D::Error> {
    #[derive(serde::Deserialize)]
    #[serde(untagged)]
    enum Written {
        Text(String),
        Whole(Steer),
    }
    let list = <Vec<Written> as serde::Deserialize>::deserialize(list)?;
    Ok(list
        .into_iter()
        .map(|words| match words {
            Written::Text(text) => text.into(),
            Written::Whole(steer) => steer,
        })
        .collect())
}
impl From<&str> for Steer {
    fn from(text: &str) -> Self {
        text.to_owned().into()
    }
}
impl From<String> for Steer {
    fn from(text: String) -> Self {
        Self {
            text,
            ..Self::default()
        }
    }
}
impl Steer {
    /// Whether they join a request, and whether it is still one that only words heard on the
    /// computer made. Words heard there never join a request of the user's.
    pub fn joins(&self, overheard: &mut bool) -> bool {
        match self.origin {
            Origin::User => *overheard = false,
            Origin::PcAudio => return *overheard,
            Origin::Own => {}
        }
        true
    }
}

/// An attached file as the user gave it.
pub struct Original {
    pub bytes: Vec<u8>,
    pub extension: &'static str,
    /// "Image" or "Video".
    pub kind: &'static str,
}

/// What came with a request besides its words.
#[derive(Default)]
pub struct Submission {
    /// Pictures for the model, as data URLs.
    pub pictures: Vec<String>,
    pub originals: Vec<Original>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_retry_waits_twice_as_long_each_time_up_to_a_limit() {
        struct Wall;
        impl Clock for Wall {}
        let waits: Vec<_> = (0..9).map(|n| Wall.retry_pause(n).as_millis()).collect();
        assert_eq!(
            waits,
            [500, 1000, 2000, 4000, 8000, 16000, 32000, 32000, 32000]
        );
    }
}
