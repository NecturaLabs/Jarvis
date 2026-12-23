//! What a tool of the PC is to a request: what it is asked, what it brings, how it fails, and the
//! [`Group`] that knows how to have it done.
//!
//! A group turns a call into one or more calls of the toolbox and back. It says what the toolbox must
//! know (its `setting`), answers what is asked back meanwhile, and words the end. It decides nothing:
//! `jarvis-gate` did before, by what [`Group::facts`] says of the call.

use std::{
    path::Path,
    sync::{Arc, LazyLock},
    time::Duration,
};

use jarvis_gate::{Args, Request};
use jarvis_operations::Operation;
use jarvis_program::words::line;
use jarvis_services::Place;
use jarvis_system::scope::Stop;
use jarvis_toolbox::{Call, Toolbox, lookups};
use jarvis_tools_media::Piece;
use jarvis_tools_spotify::Memory;
use jarvis_tools_web::{page, wire::Later};
use serde_json::{Map, Value};

/// Jarvis's own words, not text from outside.
pub const OWN: &str = "tool_status";
/// How often a call that runs is looked at.
const LOOK: Duration = Duration::from_millis(20);

static GATE: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/gate.json")).expect("the gate's facts")
});

/// Whether whose words these are is not in doubt.
pub fn is_trusted(origin: &str) -> bool {
    let trusted = GATE["origins"]["trusted"].as_array();
    trusted.is_some_and(|trusted| trusted.iter().any(|one| one == origin))
}

/// A path that Jarvis printed in a result, or whose file it read.
pub type Reference = jarvis_gate::Reference;

/// What a call brought (`Result` of `jarvis/operations.py`).
#[derive(Clone, Debug)]
pub struct Done {
    /// What the model reads.
    pub text: String,
    /// Where that comes from.
    pub origin: String,
    pub is_ok: bool,
    /// A sentence for the user that says it all.
    pub spoken: String,
    /// The same, to be read.
    pub written: String,
    /// Jarvis's own word on it to the model. It follows the text and is never taken for data.
    pub note: String,
    /// A picture that a window may show, by its name in Jarvis's folder, with its words.
    pub picture: Option<(String, String)>,
    /// Pictures for the model, each with its name, as data URLs.
    pub looks: Vec<(String, String)>,
    /// It is not `is_ok`, and yet it did something.
    pub has_acted: bool,
    /// Nobody knows whether it did something.
    pub is_uncertain: bool,
    /// The request is to end without a word.
    pub is_quiet: bool,
    pub is_truncated: bool,
    /// How hard the model is to think from now on, and the mode the request is to go on in.
    pub effort: String,
    pub mode: String,
    /// What kind of failure it is, for the engine.
    pub category: String,
    /// The paths that Jarvis itself printed, and the text of others beside them.
    pub entries: Vec<Reference>,
    pub prose: String,
}

impl Default for Done {
    fn default() -> Self {
        Self {
            text: String::new(),
            origin: OWN.into(),
            is_ok: true,
            spoken: String::new(),
            written: String::new(),
            note: String::new(),
            picture: None,
            looks: Vec::new(),
            has_acted: false,
            is_uncertain: false,
            is_quiet: false,
            is_truncated: false,
            effort: String::new(),
            mode: String::new(),
            category: String::new(),
            entries: Vec::new(),
            prose: String::new(),
        }
    }
}

impl Done {
    pub fn of(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            ..Self::default()
        }
    }

    /// A call that did not do what was asked. `text` is the whole of what is said of it.
    pub fn not(text: impl Into<String>, category: &str) -> Self {
        Self {
            text: text.into(),
            is_ok: false,
            category: category.into(),
            ..Self::default()
        }
    }
}

/// Which way a call failed. Each is an exception of `jarvis/operations.py`.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum How {
    /// It was tried and did not work.
    Failed,
    /// It was not allowed, or not asked for by the user.
    Refused,
    /// It was asked too early. The same call may come again.
    Nudged,
    Stopped,
    /// It may or may not have done something.
    Uncertain,
    /// A fault of Jarvis.
    Broken,
}

/// Why a call has no result.
#[derive(Clone, Debug)]
pub struct Failed {
    pub how: How,
    pub why: String,
    /// Where the words of `why` come from.
    pub origin: String,
    pub note: String,
}

impl Failed {
    pub fn new(how: How, why: impl Into<String>) -> Self {
        Self {
            how,
            why: why.into(),
            origin: OWN.into(),
            note: String::new(),
        }
    }

    /// The same in words of others, with Jarvis's own `note` beside them.
    pub fn said_by(self, origin: &str, note: impl Into<String>) -> Self {
        Self {
            origin: origin.into(),
            note: note.into(),
            ..self
        }
    }
}

/// A failure as the model reads it and as the audit log keeps it.
pub struct Reported {
    pub done: Done,
    pub event: &'static str,
    /// The field of the event, and what it holds.
    pub field: (&'static str, String),
}

static REPLIES: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(jarvis_contracts::REPLIES).expect("the replies are JSON")
});

/// The start of a reason, an error or a result that the audit log keeps.
pub fn audited(text: &str) -> &str {
    let most = GATE["compared"]["audited"].as_u64().unwrap_or_default();
    let end = text
        .char_indices()
        .nth(usize::try_from(most).unwrap_or(usize::MAX));
    end.map_or(text, |(end, _)| &text[..end])
}

/// The word that a failure begins with: refused, failed, not run, uncertain, stopped.
pub fn prefix(at: usize) -> &'static str {
    REPLIES["failed_call"][at].as_str().unwrap_or_default()
}

/// What is said of a failure of `tool` (`failure` in `jarvis/failures.py`).
pub fn reported(failed: &Failed, tool: &Operation, args: &Args) -> Reported {
    let own = is_trusted(&failed.origin);
    let (event, field) = match failed.how {
        How::Uncertain => ("tool_uncertain", ("error", failed.why.clone())),
        How::Stopped => ("tool_stopped", ("reason", audited(&failed.why).to_owned())),
        _ => ("tool_failed", ("error", audited(&failed.why).to_owned())),
    };
    let done = match failed.how {
        How::Uncertain => uncertain(tool, args, &failed.origin),
        How::Stopped => Done::not(line(prefix(4), &failed.why, ""), "cancelled"),
        How::Broken => {
            let said = &REPLIES["defect"];
            let word = |name: &str| said[name].as_str().unwrap_or_default();
            Done::not(line(prefix(1), word("reason"), word("step")), "failed")
        }
        How::Failed | How::Refused | How::Nudged => {
            let prefix = prefix(usize::from(failed.how != How::Refused));
            // Words of others are passed on as they came.
            let text = if own {
                line(prefix, &failed.why, "")
            } else {
                format!("{prefix}: {}", failed.why)
            };
            Done {
                origin: failed.origin.clone(),
                note: failed.note.clone(),
                ..Done::not(text, "")
            }
        }
    };
    Reported { done, event, field }
}

/// What a call may have done is told with what it was. What others wrote in that stays apart from
/// Jarvis's own words.
fn uncertain(tool: &Operation, args: &Args, origin: &str) -> Done {
    let said = &REPLIES["uncertain_call"];
    let word = |name: &str| said[name].as_str().unwrap_or_default();
    let what = tool.summary(args).unwrap_or_else(|| word("what").into());
    let what = what.trim().trim_end_matches('.').to_owned();
    let is_own = is_trusted(origin);
    let mut reason = word("reason").to_owned();
    if is_own && !what.is_empty() {
        reason += &format!(" ({what})");
    }
    let text = line(prefix(3), &reason, word("step"));
    let done = if is_own || what.is_empty() {
        Done::not(text, "")
    } else {
        Done {
            origin: origin.into(),
            note: text,
            ..Done::not(format!("{what}."), "")
        }
    };
    Done {
        is_uncertain: true,
        ..done
    }
}

/// Answers what a call asks back while it runs. Left out is refused, or has no answer.
pub trait Answers: Send + Sync {
    /// Whether an address that others gave may be opened.
    fn may_open<'a>(&'a self, _address: &'a str) -> Later<'a, bool> {
        Box::pin(async { false })
    }

    /// A download began: what is said of it, and the note to the model.
    fn started(&self, _text: &str, _note: &str) {}

    /// The words in a piece of sound.
    fn hear<'a>(&'a self, _piece: Piece<'a>) -> Later<'a, Option<String>> {
        Box::pin(async { None })
    }

    /// Shows the model a picture of a video.
    fn show<'a>(&'a self, _name: &'a str, _file: &'a Path) -> Later<'a, bool> {
        Box::pin(async { false })
    }

    /// How names sound, to compare them with what was heard.
    fn sounds(&self, names: Vec<String>) -> Later<'_, Vec<Option<String>>> {
        Box::pin(async move { vec![None; names.len()] })
    }

    /// What holds later requests to Spotify back.
    fn keep(&self, _memory: &Memory) -> Later<'_, ()> {
        Box::pin(async {})
    }

    /// Whether a renewed login may be saved.
    fn may_save(&self) -> Later<'_, bool> {
        Box::pin(async { false })
    }

    /// What a look-up asks, as `jarvis_toolbox::lookups` names it. Null is no answer.
    fn look_up<'a>(&'a self, _about: &'a str, _asked: Value) -> Later<'a, Value> {
        Box::pin(async { Value::Null })
    }

    /// What a look-up tells.
    fn tell(&self, _said: Value) {}
}

/// Has no answer to anything.
pub struct Nobody;

impl Answers for Nobody {}

/// Hands what the toolbox asks to [`Answers`].
struct Back<T>(T);

impl<T: Answers> page::Gate for Back<T> {
    fn may_open<'a>(&'a self, address: &'a str) -> Later<'a, bool> {
        self.0.may_open(address)
    }
}

impl<T: Answers> jarvis_tools_media::Caller for Back<T> {
    fn started(&self, text: &str, note: &str) {
        self.0.started(text, note);
    }

    fn hear<'a>(&'a self, piece: Piece<'a>) -> Later<'a, Option<String>> {
        self.0.hear(piece)
    }

    fn show<'a>(&'a self, name: &'a str, file: &'a Path) -> Later<'a, bool> {
        self.0.show(name, file)
    }
}

impl<T: Answers> jarvis_tools_spotify::Caller for Back<T> {
    fn sounds(&self, names: Vec<String>) -> Later<'_, Vec<Option<String>>> {
        self.0.sounds(names)
    }

    fn keep(&self, memory: &Memory) -> Later<'_, ()> {
        self.0.keep(memory)
    }

    fn may_save(&self) -> Later<'_, bool> {
        self.0.may_save()
    }
}

impl<T: Answers> lookups::Caller for Back<T> {
    fn look_up<'a>(&'a self, about: &'a str, asked: Value) -> Later<'a, Value> {
        self.0.look_up(about, asked)
    }

    fn tell(&self, said: Value) {
        self.0.tell(said);
    }
}

/// What the calls of a request are done with.
pub struct Desk {
    pub toolbox: Arc<Toolbox>,
    pub place: Place,
    /// The settings as the mode has them.
    pub values: Map<String, Value>,
    /// What the log calls the request.
    pub request: String,
    /// Set when the request is to end.
    pub stop: Stop,
}

/// What the toolbox said.
#[derive(Debug)]
pub enum Answer {
    /// It does not take the call. Nothing was done.
    NotTaken,
    /// It failed inside, or gave no answer in time. What it did is not known.
    Unknown,
    Said(Value),
}

impl Answer {
    /// What was said, for a call that changes nothing: without it the call just failed.
    pub fn read(self, missing: &str) -> Result<Value, Failed> {
        match self {
            Self::Said(said) => Ok(said),
            Self::NotTaken | Self::Unknown => Err(Failed::new(How::Failed, missing)),
        }
    }

    /// The same for a call that changes something. One that may have is told as that.
    pub fn done(self, missing: &str) -> Result<Value, Failed> {
        match self {
            Self::Unknown => Err(Failed::new(How::Uncertain, missing)),
            answer => answer.read(missing),
        }
    }
}

impl Desk {
    /// Has the toolbox do a call and waits for it, `within` this time at most. `answers` has what
    /// is asked back. When the request ends the call is told to stop, and still answers.
    pub fn ask(
        &self,
        name: &str,
        args: Value,
        setting: Value,
        within: Duration,
        session: &str,
        answers: impl Answers + 'static,
    ) -> Answer {
        let call = Call {
            request: self.request.clone(),
            session: session.into(),
            name: name.into(),
            args,
            setting,
        };
        let until = std::time::Instant::now() + within;
        let mut running = self
            .toolbox
            .begin(call, &self.stop, Arc::new(Back(answers)));
        loop {
            match running.wait(LOOK) {
                Ok(Ok(Value::Null)) => return Answer::NotTaken,
                Ok(Ok(Value::Object(said))) if said.is_empty() => return Answer::Unknown,
                Ok(Ok(said)) => return Answer::Said(said),
                Ok(Err(_)) => return Answer::Unknown,
                Err(_) if std::time::Instant::now() > until => return Answer::Unknown,
                Err(goes_on) => running = goes_on,
            }
        }
    }
}

/// A call as its group gets it.
pub struct Asked<'a> {
    pub tool: &'a Operation,
    /// Checked, without the agent's own.
    pub args: &'a Args,
    /// Whose request it is, and what came into it until the call began.
    pub request: &'a Request,
    pub desk: &'a Desk,
}

/// What decides about a call and is only known where its tool is.
#[derive(Clone, Debug, Default)]
pub struct Facts {
    /// Why the call is serious. Empty when it is not.
    pub serious: String,
    /// It acts on nothing that outside text could have named.
    pub is_unsteered: bool,
    /// Arguments of which the audit log keeps a digest, for this call alone.
    pub withheld: Vec<String>,
}

/// Tools that are done in one way.
pub trait Group: Send + Sync {
    /// Whether the tool of this name is one of these.
    fn has(&self, tool: &str) -> bool;

    /// What the gate must know of a call. An error counts as serious.
    fn facts(&self, _asked: &Asked<'_>) -> Result<Facts, Failed> {
        Ok(Facts::default())
    }

    /// Finds what a call that may run acts on, and binds it to the arguments. The audit log then has
    /// what was really meant.
    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        Ok(asked.args.clone())
    }

    /// Does the call, on a thread of its own.
    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed>;

    /// A result's text as the audit log may hold it.
    fn kept(&self, text: &str) -> String {
        text.into()
    }
}
