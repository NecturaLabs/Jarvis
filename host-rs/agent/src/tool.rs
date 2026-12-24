//! What a tool of the PC is to a request: what it is asked, what it brings, how it fails, and the
//! [`Group`] that knows how to have it done.
//!
//! A group turns a call into one or more calls of the toolbox and back. It says what the toolbox must
//! know (its `setting`), answers what is asked back meanwhile, and words the end. It decides nothing:
//! `jarvis-gate` did before, by what [`Group::facts`] says of the call.
//!
//! A group knows its request by [`Asked`] alone. Where the calls are done is the [`Desk`]'s: another
//! toolbox, place and settings make the same group one of another place.

use std::{
    any::Any,
    collections::{HashMap, HashSet},
    path::Path,
    sync::{
        Arc, LazyLock, Mutex, MutexGuard, PoisonError,
        mpsc::{Receiver, channel},
    },
    thread,
    time::{Duration, Instant},
};

use jarvis_gate::{Args, OwnerOnly, Request};
use jarvis_operations::{Channel, Operation};
use jarvis_program::{log, words::line};
use jarvis_services::Place;
use jarvis_system::scope::Stop;
use jarvis_toolbox::{Call, Running, Toolbox, lookups, switching};
use jarvis_tools_media::{Piece, facts::say as say_of_media};
use jarvis_tools_spotify::Memory;
use jarvis_tools_web::{page, wire::Later};
use serde_json::{Map, Value};
use tokio::time::sleep;

use crate::{limits::Limits, observed::Observed};

/// Jarvis's own words, not text from outside.
pub const OWN: &str = "tool_status";
/// How often a call that runs is looked at.
const LOOK: Duration = Duration::from_millis(20);

pub(crate) static GATE: LazyLock<Value> = LazyLock::new(|| {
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
    /// The user hears what it made, such as a verse of a song.
    pub has_sounded: bool,
    /// The request is to end without a word.
    pub is_quiet: bool,
    /// The conversation is to be forgotten once the request has ended.
    pub forgets: bool,
    pub is_truncated: bool,
    /// How hard the model is to think from now on, and the mode the request is to go on in.
    pub effort: String,
    pub mode: String,
    /// What kind of failure it is, for the engine.
    pub category: String,
    /// The paths that Jarvis itself printed, and the text of others beside them.
    pub entries: Vec<Reference>,
    pub prose: String,
    /// How long it took that is not the request's own time, such as a wait for the user. The request
    /// gets it back.
    pub waited: Duration,
    /// What was measured of a page that the user builds.
    pub observed: Option<Box<Observed>>,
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
            has_sounded: false,
            is_quiet: false,
            forgets: false,
            is_truncated: false,
            effort: String::new(),
            mode: String::new(),
            category: String::new(),
            entries: Vec::new(),
            prose: String::new(),
            waited: Duration::ZERO,
            observed: None,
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
    /// As that of [`Done`].
    pub waited: Duration,
    /// What kind of failure it is, where that is not told by `how`.
    pub category: &'static str,
}

impl Failed {
    pub fn new(how: How, why: impl Into<String>) -> Self {
        Self {
            how,
            why: why.into(),
            origin: OWN.into(),
            note: String::new(),
            waited: Duration::ZERO,
            category: "",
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

/// What is said of a failure (`failure` in `jarvis/failures.py`) of a call that was to do `what`.
pub fn reported(failed: &Failed, what: &str) -> Reported {
    let own = is_trusted(&failed.origin);
    let (event, field) = match failed.how {
        How::Uncertain => ("tool_uncertain", ("error", failed.why.clone())),
        How::Stopped => ("tool_stopped", ("reason", audited(&failed.why).to_owned())),
        _ => ("tool_failed", ("error", audited(&failed.why).to_owned())),
    };
    let done = match failed.how {
        How::Uncertain => uncertain(what, &failed.origin),
        How::Stopped => Done::not(line(prefix(4), &failed.why, ""), "cancelled"),
        How::Broken => {
            let said = &REPLIES["defect"];
            let word = |name: &str| said[name].as_str().unwrap_or_default();
            Done::not(line(prefix(1), word("reason"), word("step")), "failed")
        }
        How::Failed | How::Refused | How::Nudged => {
            // A nudge is a refusal, too. Only the same call may come again.
            let prefix = prefix(usize::from(failed.how == How::Failed));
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
    let done = Done {
        waited: failed.waited,
        ..done
    };
    Reported { done, event, field }
}

/// What a call may have done is told with what it was. What others wrote in that stays apart from
/// Jarvis's own words.
fn uncertain(what: &str, origin: &str) -> Done {
    let said = &REPLIES["uncertain_call"];
    let word = |name: &str| said[name].as_str().unwrap_or_default();
    let what = what.trim().trim_end_matches('.');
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

    /// How names sound, to compare them with what was heard. None: only their spelling tells.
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

    /// What a switch asks of the Jarvis it changes, as `jarvis_toolbox::switching` names it. Without an
    /// answer nothing is switched.
    fn own<'a>(&'a self, _what: &'a str) -> Later<'a, Option<bool>> {
        Box::pin(async { None })
    }

    /// What a switch has for the audit log.
    fn audit(&self, _event: &str, _about: Value) {}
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

/// For a call that is part of no request.
pub(crate) fn beside(answers: impl Answers + 'static) -> Arc<dyn jarvis_toolbox::Caller> {
    Arc::new(Back(answers))
}

/// For a call that asks nothing back.
pub(crate) fn nobody() -> Arc<dyn jarvis_toolbox::Caller> {
    Arc::new(Back(Nobody))
}

impl<T: Answers> switching::Caller for Back<T> {
    fn own<'a>(&'a self, what: &'a str) -> Later<'a, Option<bool>> {
        self.0.own(what)
    }

    fn audit(&self, event: &str, about: Value) {
        self.0.audit(event, about);
    }

    fn started(&self, line: &str) {
        self.0.started(line, "");
    }
}

/// What the calls of a request are done with.
pub struct Desk {
    pub toolbox: Arc<Toolbox>,
    pub place: Place,
    /// The settings as the mode has them.
    pub values: Map<String, Value>,
    /// Those of the channel, such as how much of a result the model reads.
    pub limits: Limits,
    pub channel: Channel,
    /// The voice service itself asks, so it runs.
    pub is_service: bool,
    /// The names of the tools that the model is offered.
    pub offered: Vec<String>,
    /// Jarvis's own.
    pub version: String,
    /// The session of the user's that goes on, whose transcript is kept. Empty: there is none.
    pub session: String,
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

/// Why something gave nothing whose request ended.
pub fn stopped() -> Failed {
    Failed::new(How::Stopped, say_of_media("watch", "stopped", &[]))
}

/// Waits until the request is to end.
pub async fn ended(stop: &Stop) {
    while !stop.is_set() {
        sleep(LOOK).await;
    }
}

/// Looks at a call for a moment, and gives it back when it still goes on.
fn look(running: Running, until: Instant) -> Result<Answer, Running> {
    match running.wait(LOOK) {
        Ok(Ok(Value::Null)) => Ok(Answer::NotTaken),
        Ok(Ok(Value::Object(said))) if said.is_empty() => Ok(Answer::Unknown),
        Ok(Ok(said)) => Ok(Answer::Said(said)),
        Ok(Err(_)) => Ok(Answer::Unknown),
        Err(_) if Instant::now() > until => Ok(Answer::Unknown),
        Err(goes_on) => Err(goes_on),
    }
}

fn wait(mut running: Running, until: Instant) -> Answer {
    loop {
        match look(running, until) {
            Ok(answer) => return answer,
            Err(goes_on) => running = goes_on,
        }
    }
}

impl Desk {
    fn begin(
        &self,
        name: &str,
        args: Value,
        setting: Value,
        session: &str,
        answers: impl Answers + 'static,
        stop: &Stop,
    ) -> Running {
        let call = Call {
            request: self.request.clone(),
            session: session.into(),
            name: name.into(),
            args,
            setting,
        };
        self.toolbox.begin(call, stop, Arc::new(Back(answers)))
    }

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
        let until = Instant::now() + within;
        let running = self.begin(name, args, setting, session, answers, &self.stop);
        wait(running, until)
    }

    /// The same for a call that changes nothing. Nobody waits for it once the request ends.
    pub fn look_up(
        &self,
        name: &str,
        args: Value,
        setting: Value,
        within: Duration,
        session: &str,
        answers: impl Answers + 'static,
    ) -> Result<Answer, Failed> {
        let (_first, never) = channel();
        self.look_up_first(
            name,
            args,
            setting,
            within,
            session,
            answers,
            &never,
            |_| {},
        )
    }

    /// The same for one that may go on after its answer. Its `answers` hand that to `first`, and `over`
    /// is told how the call ended.
    #[expect(
        clippy::too_many_arguments,
        reason = "those of `look_up`, and what comes later"
    )]
    pub fn look_up_first(
        &self,
        name: &str,
        args: Value,
        setting: Value,
        within: Duration,
        session: &str,
        answers: impl Answers + 'static,
        first: &Receiver<Value>,
        over: impl FnOnce(Answer) + Send + 'static,
    ) -> Result<Answer, Failed> {
        let until = Instant::now() + within;
        let running = self.begin(name, args, setting, session, answers, &self.stop);
        first_of(running, until, &self.stop, first, over)
    }

    /// The same for one that is no part of the request: once it has begun, it goes on to its own end,
    /// whatever becomes of the request.
    #[expect(clippy::too_many_arguments, reason = "those of `look_up_first`")]
    pub fn set_going(
        &self,
        name: &str,
        args: Value,
        setting: Value,
        within: Duration,
        session: &str,
        answers: impl Answers + 'static,
        first: &Receiver<Value>,
        over: impl FnOnce(Answer) + Send + 'static,
    ) -> Result<Answer, Failed> {
        let (until, stop) = (Instant::now() + within, Stop::default());
        let running = self.begin(name, args, setting, session, answers, &stop);
        first_of(running, until, &stop, first, over)
    }
}

/// Waits for the first word of a call, or for its end.
fn first_of(
    mut running: Running,
    until: Instant,
    stop: &Stop,
    first: &Receiver<Value>,
    over: impl FnOnce(Answer) + Send + 'static,
) -> Result<Answer, Failed> {
    loop {
        match look(running, until) {
            Ok(ended) => {
                let Ok(said) = first.try_recv() else {
                    return Ok(ended);
                };
                over(ended);
                return Ok(Answer::Said(said));
            }
            Err(goes_on) => running = goes_on,
        }
        if let Ok(said) = first.try_recv() {
            let place = log::place();
            // Without a thread to be had it ends here.
            let _ = thread::Builder::new()
                .name("jarvis-ahead".into())
                .spawn(move || {
                    log::write_to(place);
                    over(wait(running, until));
                });
            return Ok(Answer::Said(said));
        }
        if stop.is_set() {
            return Err(stopped());
        }
    }
}

/// The texts whose numbers somebody gave the model, for a tool that takes none it made up.
#[derive(Clone, Debug, Default)]
pub struct Given {
    /// The user's own words, with what they pasted.
    pub words: Vec<Arc<str>>,
    /// The conversation before, the newest first.
    pub remembered: Vec<Arc<str>>,
    /// What calls brought that the model has read.
    pub results: Vec<Arc<str>>,
}

/// What the calls of a request remember of each other.
#[derive(Debug, Default)]
pub struct Once(Mutex<Said>);

#[derive(Debug, Default)]
struct Said {
    refused: HashMap<String, u64>,
    told: HashSet<String>,
}

/// How many refusals a request keeps (`MAX_ONCE`). It forgets none, so that a retry always runs.
const MOST_REFUSED: usize = 64;

impl Once {
    fn said(&self) -> MutexGuard<'_, Said> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Whether the model was told of `what` in this request. From now on it was.
    pub fn was_told(&self, what: &str) -> bool {
        !self.said().told.insert(what.into())
    }

    /// The same, without telling it.
    pub fn knows(&self, what: &str) -> bool {
        self.said().told.contains(what)
    }

    /// Takes back that the model was told: it is not so any more.
    pub fn forget(&self, what: &str) {
        self.said().told.remove(what);
    }
}

/// A request as one of its calls finds it.
#[derive(Clone, Debug)]
pub struct Moment {
    /// Whose it is, and what came into it until the call began.
    pub request: Arc<Request>,
    /// It was heard in PC audio, and the call changes nothing outside the sandbox: it counts as the
    /// user's own.
    pub is_contained: bool,
    /// What was said in PC audio when it began so.
    pub heard: Arc<str>,
    /// How many messages of the model had calls, with the one of this call.
    pub message: u64,
    /// How many calls that message has.
    pub beside: usize,
    /// Whether a call that changes something was tried before.
    pub has_acted: bool,
    /// When the time of the request is over.
    pub until: Instant,
    pub given: Arc<Given>,
    pub once: Arc<Once>,
}

impl Moment {
    /// Whether the user asked for it just now.
    pub fn is_the_users(&self) -> bool {
        let goes_on = matches!(&*self.request.noted, "timed_out" | "closed");
        (!self.request.foreign || self.is_contained) && !goes_on
    }

    /// The words that ask for a change of the sandbox: the user's, or there what PC audio said.
    pub fn asking_words(&self) -> String {
        if self.is_contained && !self.heard.is_empty() {
            let heard = std::iter::once(&*self.heard);
            let added = self.request.words.iter().skip(1).map(String::as_str);
            let said: Vec<_> = heard.chain(added).filter(|it| !it.is_empty()).collect();
            return said.join("\n");
        }
        self.request.owner()
    }

    /// Refuses what is only for the user's own request.
    pub fn allows(&self, rule: &OwnerOnly) -> Result<(), Failed> {
        let refused = rule.refuses(&self.request, self.is_contained);
        refused.map_or(Ok(()), |why| Err(Failed::new(How::Refused, why)))
    }

    /// Whether to refuse `what` now: once in a request, until the model has read that it was. Asked
    /// again in a later message it runs.
    pub fn refuses_once(&self, what: &str) -> bool {
        let mut said = self.once.said();
        if let Some(message) = said.refused.get(what) {
            return *message == self.message;
        }
        if said.refused.len() >= MOST_REFUSED {
            return false;
        }
        said.refused.insert(what.into(), self.message);
        true
    }
}

/// A call as its group gets it.
pub struct Asked<'a> {
    pub tool: &'a Operation,
    /// Checked, without the agent's own. Those of [`Group::run`] are the ones that `prepare` gave.
    pub args: &'a Args,
    pub moment: &'a Moment,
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

/// Tools that are done in one way, for one conversation. What they remember goes with it.
///
/// A call goes through `facts`, the gate, `prepare`, the audit log, `run`, and what the model reads of
/// it is told to `delivered`. Only `run` is on a thread of its own, several at once.
pub trait Group: Send + Sync {
    /// Whether the tool of this name is one of these.
    fn has(&self, tool: &str) -> bool;

    /// Whether it can be used now. One that cannot is never run.
    fn is_offered(&self, _tool: &str) -> bool {
        true
    }

    /// What the gate must know of a call. An error counts as serious.
    fn facts(&self, _asked: &Asked<'_>) -> Result<Facts, Failed> {
        Ok(Facts::default())
    }

    /// Finds what a call that may run acts on, and binds it to the arguments. The audit log then has
    /// what was really meant.
    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        Ok(asked.args.clone())
    }

    /// Does the call.
    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed>;

    /// What a call does in a few words, for one of which nobody knows whether it did.
    fn summary(&self, asked: &Asked<'_>) -> String {
        asked.tool.summary(asked.args).unwrap_or_else(|| {
            let usual = REPLIES["uncertain_call"]["what"].as_str();
            usual.unwrap_or_default().into()
        })
    }

    /// The arguments of a call that was `cut`, up to where they make sense by themselves. None: they never do.
    fn start_of(&self, _desk: &Desk, _tool: &str, _cut: &str) -> Option<Args> {
        None
    }

    /// Tells what of a result the model reads. True: it has now read all of the file that was shown.
    fn delivered(&self, _asked: &Asked<'_>, _read: &str) -> bool {
        false
    }

    /// A result's text as the audit log may hold it.
    fn kept(&self, text: &str) -> String {
        text.into()
    }

    /// The part of a result whose numbers somebody gave, where the rest repeats the call.
    fn answer_in<'a>(&self, text: &'a str) -> &'a str {
        text
    }

    /// The arguments, as they are bound, of which the audit log keeps a digest. It is asked for each line.
    fn withheld(&self, _tool: &str, _args: &Args) -> Vec<String> {
        Vec::new()
    }

    /// Whether what a call brought stays true, so that a later request need not make it again.
    fn stays(&self, _tool: &str, _args: &Args) -> bool {
        false
    }

    /// The words that a call looks for in other conversations.
    fn looks_for(&self, _tool: &str, _args: &Args) -> Option<String> {
        None
    }

    /// Hears the user's own words of each request, with those they add. What a scheduled one asks is the
    /// model's and never told here: an address in it would count as given by the user.
    fn heard(&self, _words: &str) {}

    /// Hears what files and commands gave the model: an address in it was not made up.
    fn gave(&self, _text: &str) {}

    /// What the same tools of another mode must know, when the request or the conversation goes on there.
    fn memory(&self) -> Option<Arc<dyn Any + Send + Sync>> {
        None
    }

    /// Goes on with the `memory` of the mode before.
    fn go_on(&mut self, _memory: Arc<dyn Any + Send + Sync>) {}

    /// The conversation goes on in another mode: what works on for it in this one ends.
    fn left(&self, _desk: &Desk) {}

    /// The conversation is over: what works on for it ends, and what is kept for it goes.
    fn over(&self, desk: &Desk) {
        self.left(desk);
    }
}
