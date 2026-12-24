//! One request, worked out by the engine in this process: what it asks for reaches the model and the
//! tools, and what it says reaches the front (`jarvis_host/enginerequest.py`, `engineagent.py`,
//! `enginetold.py`).
//!
//! The request's own thread decides and notes everything. The engine, each question to the model and
//! each tool have a thread of their own, and leave what they have in one channel.

use std::{
    collections::HashSet,
    panic::{AssertUnwindSafe, catch_unwind},
    sync::{
        Arc, Condvar, LazyLock, Mutex, PoisonError,
        atomic::{AtomicBool, Ordering},
        mpsc::{Receiver, RecvTimeoutError, Sender, channel},
    },
    thread::{self, Scope},
    time::{Duration, Instant},
};

use jarvis_contracts::TEXTS;
use jarvis_engine::{Origin, agent::partial_reply};
use jarvis_engine_process::{
    memory::Engine,
    messages::{Message, Start},
};
use jarvis_gate::Args;
use jarvis_model::{
    client::completion,
    fault::{Fault, Kind},
};
use jarvis_operations::{INDEX, Operation, groups};
use jarvis_program::{log, pyjson::dumps};
use jarvis_records::bytes;
use jarvis_system::scope::Stop;
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::{
    call::{self, PC_AUDIO},
    calls::{Admitted, Calls, Told, Wanted, unknown},
    conversation,
    gate::Ready,
    model::{Model, Patience, Piece},
    room::{cost, tokens},
    setup::Setup,
    shortcuts::Meant,
    tool::{Done, Moment},
    turn::Turn,
};

/// How often a stop is looked for, and how often the engine hears that the model still loads.
const LOOK: Duration = Duration::from_millis(5);
const WAITS: Duration = Duration::from_secs(2);
/// For the engine to end a request that was stopped, and past its time to end it by itself.
const ENDS: Duration = Duration::from_secs(5);
const LATE_S: f64 = 5.0;
/// On top of the time of a request whose model loads first, and when the front hears of that again.
pub const LOADS: Duration = Duration::from_secs(180);
const STILL: Duration = Duration::from_secs(15);
/// The most often a front hears how an answer goes.
const PACE: Duration = Duration::from_millis(500);
/// Characters of its thinking that a later request reads again.
const MOST_THOUGHT: usize = 1500;
/// The call that carries a reply.
pub(crate) const REPLIES: &str = "no_action";
/// The origin of the user's own words.
pub(crate) const OWNER: &str = "owner_speech";
/// How often the front hears of a tool that a request which is over still waits for.
const STILL_ENDS: Duration = Duration::from_secs(5);

/// Does what may go on for long once `stop` is set, and says meanwhile that it still ends.
pub fn ends_slowly<T>(hears: &dyn Hears, stop: &Stop, does: impl FnOnce() -> T) -> T {
    let (goes_on, over) = channel::<()>();
    thread::scope(|scope| {
        let says = thread::Builder::new().name("jarvis-ends".into());
        // Without a thread to be had nobody says it.
        let _ = says.spawn_scoped(scope, move || {
            while over.recv_timeout(STILL_ENDS) == Err(RecvTimeoutError::Timeout) {
                if stop.is_set() {
                    hears.still_ends();
                }
            }
        });
        let done = does();
        drop(goes_on);
        done
    })
}
/// Calls that are ways to go on, and no actions.
const GO_ON: [&str; 4] = ["think_harder", "switch_model", "use_tools", REPLIES];

/// What the engine may have decided by itself, with what of it is kept.
static DECISIONS: LazyLock<Value> = LazyLock::new(|| {
    let engine: Value = serde_json::from_str(include_str!("../../../contracts/engine.json"))
        .expect("the messages are JSON");
    engine["decisions"].clone()
});

/// How the answer goes that is being written.
#[derive(Clone, Debug)]
pub struct Progress {
    /// `thinking`, `reply` or the tool whose call it writes.
    pub doing: String,
    pub tokens: u64,
    pub seconds: f64,
    /// Tokens a second, once it writes for one.
    pub rate: f64,
    /// Which answer of the request it is.
    pub step: u64,
    /// What the last action said that it did.
    pub last: String,
}

/// Words that somebody said over a request while it ran.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Over {
    pub text: String,
    /// Whose they are, by how they were heard: `owner_speech`, or `pc_audio`.
    pub origin: String,
    /// What was heard of the answer before them.
    pub heard: String,
    /// PC audio played just before.
    pub overlap: bool,
}

/// The front that the user looks at.
pub trait Hears: Sync {
    /// The model loads first.
    fn waking(&self) {}
    fn still_waiting(&self) {}
    /// Whether an answer is shown before it is whole.
    fn shows(&self) -> bool {
        false
    }
    /// Whether it shows the reply as it grows, and so also what a stopped request did.
    fn drafts(&self) -> bool {
        false
    }
    fn progress(&self, _now: &Progress) {}
    /// The reply as far as it was checked.
    fn draft(&self, _reply: &str) {}
    /// A line of Jarvis's own while the request runs, such as that a change of the mode takes a while.
    fn says(&self, _line: &str) {}
    /// A sentence of the answer, once it was checked, for one that says it aloud. What follows drops what
    /// was not heard yet: `hush` as the answer was none after all, and `quiet` as the user asked for that.
    fn say(&self, _sentence: &str) {}
    fn hush(&self) {}
    fn quiet(&self) {}
    /// The model begins to write an answer.
    fn answering(&self) {}
    /// The model's own line about its work. False: it was not said.
    fn narrate(&self, _line: &str) -> bool {
        false
    }
    /// A tool that takes long begins, and nothing was said of it.
    fn slow(&self, _tool: &str) {}
    /// Asked before each step. It waits while words over the answer are still made out, and sets the
    /// request's stop when they or the user end it.
    fn before_a_step(&self) {}
    /// Whether words that were said over the request wait to join it.
    fn is_spoken_over(&self) -> bool {
        false
    }
    /// Takes those words. Whoever said them is not asked again to say them.
    fn words(&self) -> Vec<Over> {
        Vec::new()
    }
    /// Waits until the whole answer was heard, or until words were said over it: then it is true.
    fn until_heard(&self) -> bool {
        false
    }
    /// A tool still runs for a request that is over.
    fn still_ends(&self) {}
    /// The session that the request is kept in, empty for none.
    fn session(&self, _name: &str) {}
    /// Waits until the reply was played. What of it was heard, if somebody cut it off.
    fn heard(&self) -> Option<String> {
        None
    }
    /// How the conversation was condensed after the reply.
    fn condensed(&self, _line: &str) {}
    /// Whether it is given each event of the audit log, without secrets.
    fn records(&self) -> bool {
        false
    }
    fn recorded(&self, _event: &Value) {}
}

/// Keeps the messages of a request in its transcript.
pub trait Keeps: Sync {
    fn answer(&self, message: &Value, step: u64, seconds: f64, is_overheard: bool);
    fn result(&self, call: &str, tool: &str, text: &str, is_ok: bool, origin: &str);
    /// Words that joined the request.
    fn added(&self, words: &str, origin: &str);
}

/// What a request is worked out with.
pub struct Works<'a> {
    pub calls: Calls<'a>,
    pub model: &'a dyn Model,
    pub hears: &'a dyn Hears,
    pub keeps: Option<&'a dyn Keeps>,
    pub log: Option<log::Place>,
}

/// How the engine ended.
pub struct Ended {
    /// Its `finish`. None: it was lost.
    pub finish: Option<Value>,
    /// Why the model did not answer, the last time.
    pub failure: Option<Fault>,
    /// The engine let the time of the request pass.
    pub is_late: bool,
    /// The mode in which the request is to be answered again.
    pub switched: String,
    /// The reply's own call, when it is to be said more than once.
    pub again: Option<Args>,
}

/// What a thread has for the request's own.
enum Said {
    Engine(Value),
    Finished(Option<Value>),
    Answer(String, Result<Value, Fault>),
    Ran(Box<Ran>),
}

struct Ran {
    wanted: Wanted,
    ready: Ready,
    moment: Moment,
    done: Done,
    has_ended: bool,
    took: Duration,
}

impl Ran {
    fn log(&self) {
        let outcome = if self.done.is_ok {
            log::Outcome::Ok
        } else {
            log::Outcome::Failed
        };
        log::Event::new(log::Level::Info, "tool.call.ended", "A tool call ended")
            .code("tool", &self.wanted.name)
            .outcome(outcome)
            .took(self.took)
            .count("chars", self.done.text.chars().count() as u64)
            .write();
    }
}

/// An answer as the model writes it: its words, or the reply in its call.
#[derive(Default)]
struct Written {
    words: String,
    arguments: String,
    replies: bool,
    rate: f64,
}

impl Written {
    fn feed(&mut self, piece: Piece<'_>) {
        match piece {
            Piece::Words(words) => self.words += words,
            Piece::Call {
                at: 0,
                name,
                arguments,
            } => {
                self.replies |= name == REPLIES;
                self.arguments += arguments;
            }
            Piece::Call { .. } | Piece::Thought(_) => {}
        }
    }

    fn so_far(&self) -> String {
        let reply = self
            .replies
            .then(|| partial_reply(&self.arguments))
            .flatten();
        reply.unwrap_or_else(|| self.words.clone())
    }
}

/// The lines about a model that loads. None comes once something else is said.
#[derive(Default)]
struct Cues {
    /// Whether they are over, and whether one is being said.
    state: Mutex<(bool, bool)>,
    changed: Condvar,
}

impl Cues {
    fn say(&self, hears: &dyn Hears, still: Duration) {
        for is_first in [true, false] {
            let wait = if is_first { Duration::ZERO } else { still };
            let state = self.state.lock().unwrap_or_else(PoisonError::into_inner);
            let waited = self
                .changed
                .wait_timeout_while(state, wait, |state| !state.0);
            let mut state = waited.unwrap_or_else(PoisonError::into_inner).0;
            if state.0 {
                return;
            }
            state.1 = true;
            drop(state);
            if is_first {
                hears.waking();
            } else {
                hears.still_waiting();
            }
            self.state.lock().unwrap_or_else(PoisonError::into_inner).1 = false;
            self.changed.notify_all();
        }
    }

    fn settle(&self) {
        let mut state = self.state.lock().unwrap_or_else(PoisonError::into_inner);
        state.0 = true;
        self.changed.notify_all();
        drop(self.changed.wait_while(state, |state| state.1));
    }
}

struct Question {
    id: String,
    stop: Stop,
    has_begun: Arc<AtomicBool>,
    began: Instant,
    is_the_reply: bool,
    only_answers: bool,
    /// How many characters the engine takes in a reply's own call.
    takes: usize,
}

/// What the loop holds of one request.
struct Loop<'a, 'b> {
    works: &'b Works<'a>,
    turn: &'b mut Turn,
    engine: Arc<Engine>,
    request: String,
    says: Sender<Said>,
    cues: &'b Cues,
    question: Option<Question>,
    deciding: Vec<(Wanted, Admitted)>,
    running: usize,
    stopping: Option<Instant>,
    is_over: bool,
    is_cold: bool,
    told: Instant,
    /// The tools that the model read last.
    read: Value,
    raw: Arc<Mutex<Written>>,
    /// The names of words that the engine got and the model did not read yet.
    unread: HashSet<String>,
    /// The answer was heard: what is said now is another request.
    is_heard: bool,
    /// Calls that the engine showed, and those that were decided here.
    shown: Vec<(String, String, Value)>,
    here: Vec<String>,
    said: Vec<String>,
    /// Whether the user was told what the calls of the last answer do.
    is_told: bool,
    /// Of a reply that goes on what came before, and where this part of it begins.
    before: String,
    begins: Option<usize>,
    wrote: String,
    called: String,
    goes_on: bool,
    ended: Ended,
    /// What tools did that the engine did not wait for.
    after: Vec<(String, String)>,
}

fn text<'v>(value: &'v Value, name: &str) -> &'v str {
    value[name].as_str().unwrap_or_default()
}

fn args(value: &Value) -> Args {
    value.as_object().cloned().unwrap_or_default()
}

impl Works<'_> {
    fn runs(&self, wanted: Wanted, ready: Ready, moment: Moment) -> Ran {
        let began = Instant::now();
        let run = || {
            self.hears.before_a_step(); // to make it ready may have taken long
            self.calls.run(&wanted, &ready, &moment)
        };
        let ran = catch_unwind(AssertUnwindSafe(run));
        let (done, has_ended) = ran.unwrap_or_else(|_| (unknown(), false));
        Ran {
            wanted,
            ready,
            moment,
            done,
            has_ended,
            took: began.elapsed(),
        }
    }

    fn keeps(&self, wanted: &Wanted, told: &Told) {
        if let Some(keeps) = self.keeps {
            let (call, tool) = (&wanted.call, &wanted.name);
            keeps.result(call, tool, &told.kept, told.is_ok, &told.origin);
        }
    }

    /// Does what the user's own words plainly ask for, before the model is asked anything. Returns the
    /// sentence that answers the request, if the tool has one, and the call as a `start` takes it.
    pub fn plain(&self, turn: &mut Turn, meant: Meant) -> (String, Value) {
        const CALL: &str = "shortcut";
        let args = self.calls.logged(&meant.tool, &meant.args);
        let line = json!({"op": meant.tool, "args": args});
        self.calls.audit.record("shortcut", line);
        let wanted = Wanted {
            id: CALL.into(),
            call: CALL.into(),
            name: meant.tool,
            args: meant.args,
        };
        turn.next_message(1);
        turn.is_plain = true;
        let admitted = self.calls.admit(turn, &wanted);
        turn.is_plain = false;
        let (ran, done) = match admitted {
            Admitted::Not(done) => (None, done),
            Admitted::Runs(ready, moment) => {
                if self.calls.tool(&wanted.name).is_some_and(|it| it.slow) {
                    self.hears.slow(&wanted.name);
                }
                let ran = self.runs(wanted.clone(), ready, moment);
                ran.log();
                (ran.has_ended.then_some((ran.ready, ran.moment)), ran.done)
            }
        };
        let answer = done.spoken.clone();
        let ran = ran.as_ref().map(|(ready, moment)| (ready, moment));
        let told = self.calls.ran(turn, &wanted, ran, done, &mut String::new());
        let Some(told) = told else {
            return Default::default(); // no such words change the mode
        };
        self.keeps(&wanted, &told);
        let arguments = dumps(&wanted.args.clone().into());
        let function = json!({"name": wanted.name, "arguments": arguments});
        turn.work = vec![
            json!({
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": CALL, "type": "function", "function": function}],
            }),
            json!({"role": "tool", "tool_call_id": CALL, "content": told.read}),
        ];
        let ran = json!({"name": wanted.name, "args": wanted.args, "result": told.result});
        (answer, ran)
    }

    /// Works on a `start` until the request is over. A tool that still runs then is waited for.
    pub fn run(&self, turn: &mut Turn, start: Value) -> Ended {
        let request = text(&start, "request").to_owned();
        let cues = Cues::default();
        let (says, said) = channel();
        let engine = Arc::new(Engine::new({
            let says = Mutex::new(says.clone());
            move |message| {
                let says = says.lock().unwrap_or_else(PoisonError::into_inner);
                let _ = says.send(Said::Engine(message));
            }
        }));
        let is_cold = self.model.is_loaded() == Some(false);
        thread::scope(|scope| {
            if is_cold {
                turn.limit += LOADS;
                scope.spawn(|| cues.say(self.hears, STILL));
            }
            let start: Option<Start> = serde_json::from_value(start).ok();
            let (runs, ends, place) = (engine.clone(), says.clone(), self.log.clone());
            // Of its own, so that one that hangs keeps nobody waiting.
            thread::spawn(move || {
                log::write_to(place);
                let run = || start.and_then(|start| runs.run(start).ok());
                let finish = catch_unwind(AssertUnwindSafe(run)).ok().flatten();
                let _ = ends.send(Said::Finished(finish));
            });
            let mut work = Loop {
                works: self,
                turn,
                engine,
                request,
                says,
                cues: &cues,
                question: None,
                deciding: Vec::new(),
                running: 0,
                stopping: None,
                is_over: false,
                is_cold,
                told: Instant::now(),
                read: json!([]),
                raw: Arc::default(),
                unread: HashSet::new(),
                is_heard: false,
                shown: Vec::new(),
                here: Vec::new(),
                said: Vec::new(),
                is_told: false,
                before: String::new(),
                begins: None,
                wrote: String::new(),
                called: String::new(),
                goes_on: false,
                ended: Ended {
                    finish: None,
                    failure: None,
                    is_late: false,
                    switched: String::new(),
                    again: None,
                },
                after: Vec::new(),
            };
            work.until_finished(scope, &said);
            work.settle(&said);
            let mut ended = work.ended;
            for (call, read) in work.after {
                let rows = ended
                    .finish
                    .as_mut()
                    .and_then(|it| it["turn"]["work"].as_array_mut());
                let row = rows
                    .into_iter()
                    .flatten()
                    .rev()
                    .find(|row| row["tool_call_id"] == *call);
                if let Some(row) = row {
                    row["content"] = read.into();
                }
            }
            ended
        })
    }
}

impl<'a: 'b, 'b> Loop<'a, 'b> {
    fn tell(&self, message: Message) {
        if !self.is_over {
            // One that fits nothing any more came late.
            let _ = self.engine.tell(message);
        }
    }

    fn until_finished<'s>(&mut self, scope: &'s Scope<'s, '_>, said: &Receiver<Said>)
    where
        'b: 's,
    {
        loop {
            match said.recv_timeout(LOOK) {
                Ok(Said::Finished(finish)) => {
                    if let Some(finish) = finish.as_ref().filter(|it| it["outcome"] == "completed")
                    {
                        // What was said before and is not in the reply was no answer.
                        self.said
                            .retain(|line| !text(finish, "reply").contains(line));
                        self.no_answer();
                    }
                    if !self.unread.is_empty() && self.stopping.is_none() {
                        let line = "A request failed before the model read what was said over it";
                        log::Event::new(log::Level::Warning, "agent.words.lost", line).write();
                    }
                    self.ended.finish = finish;
                    return;
                }
                Ok(Said::Engine(message)) => {
                    let is_step =
                        ["model_call", "tool_call", "heard_out"].contains(&text(&message, "type"));
                    if is_step {
                        self.takes_a_step();
                    }
                    self.answer(scope, message);
                }
                Ok(Said::Answer(id, answer)) => self.answered(&id, answer),
                Ok(Said::Ran(ran)) => self.ran(*ran),
                Err(RecvTimeoutError::Timeout) => {}
                Err(RecvTimeoutError::Disconnected) => return,
            }
            if !self.looks() {
                return;
            }
        }
    }

    /// Passes on what happened outside since. False: the engine does not end what was stopped.
    fn looks(&mut self) -> bool {
        if let Some(since) = self.stopping {
            return since.elapsed() < ENDS;
        }
        if self.works.calls.desk.stop.is_set() {
            self.stop();
        } else if self.running == 0 && self.turn.left() < -LATE_S {
            self.ended.is_late = true;
            self.stop();
        } else if self.running == 0 && !self.is_heard && self.works.hears.is_spoken_over() {
            // A tool at work is let to its end first.
            self.takes_words();
        } else if self.is_cold
            && let Some(question) = &self.question
            && !question.has_begun.load(Ordering::Acquire)
            && self.told.elapsed() > WAITS
        {
            let id = question.id.clone();
            self.told = Instant::now();
            self.tell(Message::ModelWaits {
                request: self.request.clone(),
                id,
            });
        }
        true
    }

    /// Lets the front end the request before it goes on.
    fn takes_a_step(&mut self) {
        if self.stopping.is_none() {
            self.works.hears.before_a_step();
            if self.works.calls.desk.stop.is_set() {
                self.stop();
            }
        }
    }

    fn stop(&mut self) {
        if self.stopping.is_none() {
            self.stopping = Some(Instant::now());
            self.tell(Message::Stop {
                request: self.request.clone(),
            });
            self.give_up();
        }
    }

    /// Waits for the tools that still run: an action has no second answer to who asked for it.
    fn settle(&mut self, said: &Receiver<Said>) {
        self.is_over = true;
        if let Some(question) = &self.question {
            question.stop.set();
        }
        self.give_up();
        while self.running > 0 {
            match said.recv_timeout(STILL_ENDS) {
                Ok(Said::Ran(ran)) => self.ran(*ran),
                Ok(_) => {}
                Err(_) => self.works.hears.still_ends(),
            }
        }
        self.cues.settle();
    }

    fn answer<'s>(&mut self, scope: &'s Scope<'s, '_>, mut said: Value)
    where
        'b: 's,
    {
        if text(&said, "request") != self.request {
            return;
        }
        let id = text(&said, "id").to_owned();
        let request = self.request.clone();
        match text(&said, "type") {
            // Of a request that was stopped the engine waits for no answer.
            "model_call" if self.stopping.is_some() => {}
            "model_call" => self.asks(scope, id, said),
            "tool_call" => {
                let wanted = Wanted {
                    call: text(&said, "call").into(),
                    name: text(&said, "name").into(),
                    args: args(&said["args"]),
                    id,
                };
                self.decides(
                    scope,
                    wanted,
                    said["following"].as_u64().unwrap_or_default(),
                );
            }
            "cancel" => {
                if let Some(question) = self.question.as_ref().filter(|it| it.id == id) {
                    question.stop.set();
                }
                if self.deciding.iter().any(|(wanted, _)| wanted.id == id) {
                    self.give_up(); // those that were to follow never come
                }
            }
            "cut_call" => {
                let (name, cut) = (text(&said, "name"), text(&said, "arguments"));
                let args = self.works.calls.start_of(self.turn, name, cut);
                self.tell(Message::CutArgs { request, id, args });
            }
            "heard_out" => self.heard_out(id),
            "steered" => {
                for id in said["ids"].as_array().into_iter().flatten() {
                    self.unread.remove(id.as_str().unwrap_or_default());
                }
            }
            // Nothing asks the user (ADR 0041): the gate decides the call when it comes.
            "approve" => {
                let (hash, answer) = (text(&said, "hash").into(), "once".into());
                self.tell(Message::Approval {
                    request,
                    id,
                    hash,
                    answer,
                });
            }
            "event" => self.event(&said["event"].take()),
            "audit" => {
                if text(&said["event"], "event") == "steer_refused" {
                    self.unread.remove(text(&said["event"], "id")); // nobody will read them
                }
                self.audited(&said["event"]);
            }
            _ => {}
        }
    }

    /// Lets the words that were said over the request join it.
    fn takes_words(&mut self) {
        for over in self.works.hears.words() {
            let words = over.text.trim();
            if words.is_empty() {
                continue;
            }
            let is_own = over.origin == OWNER;
            let request = &self.turn.request;
            let (is_foreign, is_granted) = (request.foreign, request.delegated);
            let about = json!({"text": crate::tool::audited(words), "origin": over.origin});
            // Nobody else has a say in a request of the user's, or in one that they took over.
            if !is_own && !(over.origin == PC_AUDIO && is_foreign) {
                self.record("steer_refused", about);
                continue;
            }
            self.record("steered", about);
            if let Some(keeps) = self.works.keeps {
                keeps.added(words, &over.origin);
            }
            let mut note = String::new();
            if is_own {
                if is_foreign {
                    self.turn.is_taken_over(over.overlap);
                    let mark = json!({"pc_overlap": true});
                    self.record("taken_over", if over.overlap { mark } else { json!({}) });
                }
                self.turn.adds(words);
                // Once the PC's sound may have been in it, that holds for all of the request.
                self.turn.request().overlap |= over.overlap;
                for group in self.works.calls.groups {
                    group.heard(words);
                }
            } else {
                note = call::note(self.works.calls.setup, is_granted);
                let heard = call::heard(&note, words);
                let line = format!("{} {heard}", conversation::heard_more());
                self.turn.overhears(words, line);
            }
            let id = random();
            self.unread.insert(id.clone());
            self.tell(Message::Steer {
                request: self.request.clone(),
                id,
                text: words.into(),
                heard: over.heard.trim().into(),
                origin: if is_own {
                    Origin::User
                } else {
                    Origin::PcAudio
                },
                note,
                granted: !is_own && is_granted,
                typed: String::new(),
                outside: false,
            });
        }
    }

    /// Waits until the answer was heard. The engine goes on with it when words were said over it.
    fn heard_out(&mut self, id: String) {
        let began = Instant::now();
        let hears = self.works.hears;
        let is_over = hears.is_spoken_over() || hears.until_heard();
        let is_over = is_over && !self.works.calls.desk.stop.is_set();
        if is_over {
            let limits = &self.works.calls.setup.limits;
            self.turn.goes_on(began.elapsed(), limits);
            self.takes_words();
        } else {
            self.turn.limit += began.elapsed(); // the user listened: that is not the request's time
        }
        if self.unread.is_empty() {
            self.is_heard = true;
            self.tell(Message::Heard {
                request: self.request.clone(),
                id,
                stopped_at: None,
            });
        }
    }

    fn decides<'s>(&mut self, scope: &'s Scope<'s, '_>, mut wanted: Wanted, following: u64)
    where
        'b: 's,
    {
        let hears = self.works.hears;
        if self.running == 0 && self.stopping.is_none() && hears.is_spoken_over() {
            self.takes_words();
        }
        if !self.unread.is_empty() || hears.is_spoken_over() {
            // The model reads the newest words before it does anything more.
            let result = json!({
                "ok": false,
                "reason": "steered",
                "text": TEXTS.at("request").at("words_first").words(),
                "started": false,
            });
            self.tell(Message::ToolResult {
                request: self.request.clone(),
                id: wanted.id,
                result: args(&result),
            });
        } else if self.stopping.is_none() {
            // The model's own name for the call, as the engine showed it.
            let same = |row: &&(String, String, Value)| {
                row.1 == wanted.name && row.2.as_object() == Some(&wanted.args)
            };
            let rows = &self.shown;
            let row = rows.iter().filter(same).find(|row| row.0 == wanted.call);
            let row = row.or_else(|| rows.iter().find(same));
            let row = row.or_else(|| rows.iter().find(|row| row.1 == wanted.name));
            if let Some(name) = row.map(|row| row.0.clone()) {
                let at = self.shown.iter().position(|row| row.0 == name);
                at.map(|at| self.shown.remove(at));
                wanted.call = name;
            }
            self.here.push(wanted.call.clone());
            let admitted = self.works.calls.admit(self.turn, &wanted);
            let tool = self.works.calls.tool(&wanted.name);
            if let Admitted::Runs(..) = admitted
                && tool.is_some_and(|tool| tool.slow)
                && !std::mem::replace(&mut self.is_told, true)
            {
                self.works.hears.slow(&wanted.name);
            }
            self.deciding.push((wanted, admitted));
        }
        if following == 0 {
            self.begins_calls(scope);
        }
    }

    /// Runs the calls that begin together. What one of them reads counts against no other.
    fn begins_calls<'s>(&mut self, scope: &'s Scope<'s, '_>)
    where
        'b: 's,
    {
        let mut refused = Vec::new();
        for (wanted, admitted) in std::mem::take(&mut self.deciding) {
            let (ready, moment) = match admitted {
                Admitted::Not(done) => {
                    refused.push((wanted, done));
                    continue;
                }
                Admitted::Runs(ready, moment) => (ready, moment),
            };
            self.running += 1;
            let (works, says) = (self.works, self.says.clone());
            scope.spawn(move || {
                log::write_to(works.log.clone());
                let ran = works.runs(wanted, ready, moment);
                let _ = says.send(Said::Ran(Box::new(ran)));
            });
        }
        for (wanted, done) in refused {
            self.came(&wanted, None, done);
        }
    }

    fn give_up(&mut self) {
        for (wanted, admitted) in std::mem::take(&mut self.deciding) {
            match admitted {
                Admitted::Not(done) => self.came(&wanted, None, done),
                // The audit log says already that it may run.
                Admitted::Runs(ready, moment) => {
                    let done = Done::not(crate::calls::said("stopped"), "cancelled");
                    self.came(&wanted, Some((&ready, &moment)), done);
                }
            }
        }
    }

    fn ran(&mut self, ran: Ran) {
        self.running -= 1;
        ran.log();
        let ready = ran.has_ended.then_some((&ran.ready, &ran.moment));
        self.came(&ran.wanted, ready, ran.done);
    }

    fn came(&mut self, wanted: &Wanted, ready: Option<(&Ready, &Moment)>, done: Done) {
        let calls = &self.works.calls;
        let told = calls.ran(self.turn, wanted, ready, done, &mut self.ended.switched);
        let Some(told) = told else {
            self.stop(); // it is answered again in the other mode
            return;
        };
        self.works.keeps(wanted, &told);
        if self.is_over {
            self.after.push((wanted.call.clone(), told.read));
        } else if self.running == 0 && self.stopping.is_none() && self.works.hears.is_spoken_over()
        {
            self.takes_words(); // before the engine goes on, which it then does with them
        }
        let (request, id) = (self.request.clone(), wanted.id.clone());
        self.tell(Message::ToolResult {
            request,
            id,
            result: told.result,
        });
    }

    /// Asks the model. The body is the engine's, with Jarvis's own order of the tools and his tokens.
    fn asks<'s>(&mut self, scope: &'s Scope<'s, '_>, id: String, mut said: Value)
    where
        'b: 's,
    {
        let mut body = said["body"].take();
        let is_the_reply = body["stream"] == true;
        let calls = &self.works.calls;
        let names = named(&body["tools"]);
        let reply = body["tools"].as_array().into_iter().flatten();
        let mut reply = reply.filter(|it| it["function"]["name"] == REPLIES);
        let takes = reply.next().and_then(|it| {
            it["function"]["parameters"]["properties"]["reply"]["maxLength"].as_u64()
        });
        body["tools"] = in_order(calls.setup, &names);
        let mut only_answers = false;
        if is_the_reply {
            self.turn.asked = Instant::now();
            let limits = &calls.setup.limits;
            let mut levels = limits.thinking.iter().chain(&limits.raised);
            let level = levels.find(|level| body["reasoning_effort"] == level.effort);
            if let (Some(level), Some(tokens)) = (level, body["reasoning_budget_tokens"].as_u64()) {
                let most = body["max_tokens"].as_u64().unwrap_or_default();
                body["max_tokens"] = (most.saturating_sub(tokens) + level.tokens).into();
                body["reasoning_budget_tokens"] = level.tokens.into();
            }
            let has_no_tools = body["tools"].as_array().is_none_or(Vec::is_empty);
            let has_read = self.read.as_array().is_some_and(|read| !read.is_empty());
            if self.turn.answers > 0 && has_no_tools {
                only_answers = true;
                if has_read {
                    // The list stays, so that the server goes on from the prompt it holds.
                    body["tools"] = self.read.clone();
                    body["tool_choice"] = if self.goes_on {
                        "auto".into()
                    } else {
                        json!({"type": "function", "function": {"name": REPLIES}})
                    };
                }
            }
            if !only_answers && self.turn.actions.is_empty() && body["tool_choice"] == "auto" {
                body["tool_choice"] = "required".into(); // an answer is a call as well
            }
            self.goes_on = false;
            self.read = body["tools"].clone();
            let groups = groups(&calls.setup.tools).into_iter();
            let is_read = |tool: &String| names.contains(tool);
            let offered = groups.filter(|group| group.tools.iter().any(is_read));
            self.turn.offered = offered.map(|group| group.name.to_owned()).collect();
            let messages = body["messages"].as_array().into_iter().flatten();
            let messages: u64 = messages.map(cost).sum();
            self.turn.estimate = tokens(&dumps(&self.read)) + messages;
        }
        let millis = said["timeout_ms"].as_f64().unwrap_or_default();
        let patience = Patience {
            answer: Duration::from_millis(millis.max(1.0) as u64),
            load: if self.is_cold { LOADS } else { Duration::ZERO },
        };
        let question = Question {
            id: id.clone(),
            stop: calls.desk.stop.within(),
            has_begun: Arc::default(),
            began: Instant::now(),
            is_the_reply,
            only_answers,
            takes: takes.unwrap_or_default() as usize,
        };
        let (stop, begun) = (question.stop.clone(), question.has_begun.clone());
        self.question = Some(question);
        self.raw = Arc::default();
        let (works, says, engine) = (self.works, self.says.clone(), self.engine.clone());
        let (raw, request) = (self.raw.clone(), self.request.clone());
        let step = self.turn.answers + 1;
        let last = self.turn.done.last().cloned().unwrap_or_default();
        scope.spawn(move || {
            log::write_to(works.log.clone());
            let began = Instant::now();
            let (mut letters, mut shown, mut doing) = (0, None::<Instant>, String::new());
            let mut first = None;
            let mut hear = |piece: Piece<'_>| {
                begun.store(true, Ordering::Release);
                let first = *first.get_or_insert_with(|| began.elapsed());
                let new = {
                    let mut raw = raw.lock().unwrap_or_else(PoisonError::into_inner);
                    let before = if only_answers {
                        raw.so_far()
                    } else {
                        String::new()
                    };
                    raw.feed(piece);
                    let now = if only_answers {
                        raw.so_far()
                    } else {
                        String::new()
                    };
                    now.strip_prefix(&*before).unwrap_or(&now).to_owned()
                };
                let delta = match piece {
                    Piece::Thought(length) => {
                        letters += length;
                        doing = "thinking".into();
                        json!({"reasoning_content": " ".repeat(length)})
                    }
                    Piece::Words(words) => {
                        letters += words.chars().count();
                        doing = "reply".into();
                        json!({"content": words})
                    }
                    Piece::Call {
                        at,
                        name,
                        arguments,
                    } => {
                        letters += name.chars().count() + arguments.chars().count();
                        if !name.is_empty() {
                            doing = name.into();
                        }
                        let mut function = json!({"arguments": arguments});
                        if !name.is_empty() {
                            function["name"] = name.into();
                        }
                        if only_answers {
                            // The engine offered no tool to answer with.
                            json!({"content": new})
                        } else {
                            json!({"tool_calls": [{"index": at, "function": function}]})
                        }
                    }
                };
                if shown.is_none_or(|shown| shown.elapsed() >= PACE) {
                    shown = Some(Instant::now());
                    let tokens = letters as f64 / INDEX.answer.token_characters as f64;
                    let tokens = tokens.round_ties_even();
                    let seconds = (began.elapsed() - first).as_secs_f64();
                    let rate = if seconds >= 1.0 {
                        tokens / seconds
                    } else {
                        0.0
                    };
                    if rate > 0.0 {
                        raw.lock().unwrap_or_else(PoisonError::into_inner).rate = rate;
                    }
                    works.hears.progress(&Progress {
                        doing: doing.clone(),
                        tokens: tokens as u64,
                        seconds,
                        rate,
                        step,
                        last: last.clone(),
                    });
                }
                if !stop.is_set() {
                    let (request, id) = (request.clone(), id.clone());
                    let _ = engine.tell(Message::ModelDelta { request, id, delta });
                }
            };
            let is_shown = is_the_reply && works.hears.shows();
            let hear: Option<&mut (dyn FnMut(Piece<'_>) + Send)> =
                if is_shown { Some(&mut hear) } else { None };
            let ask = || works.model.ask(&body, patience, &stop, hear);
            let answer = catch_unwind(AssertUnwindSafe(ask)).unwrap_or_else(|_| {
                Err(Fault {
                    kind: Kind::Lost,
                    is_remote: false,
                    text: "a fault of Jarvis".into(),
                })
            });
            let _ = says.send(Said::Answer(id, answer));
        });
    }

    fn answered(&mut self, id: &str, answer: Result<Value, Fault>) {
        let Some(question) = self.question.take_if(|question| question.id == id) else {
            return;
        };
        self.cues.settle();
        if std::mem::take(&mut self.is_cold) {
            // Of the time to load only what the engine was told is not the request's own.
            let waited = self.told.saturating_duration_since(question.began);
            self.turn.limit -= LOADS.saturating_sub(waited);
        }
        let rate = self.raw.lock().unwrap_or_else(PoisonError::into_inner).rate;
        if rate > 0.0 {
            self.turn.rate = rate;
        }
        let (request, id) = (self.request.clone(), id.to_owned());
        let mut message = match answer {
            Ok(message) => message,
            Err(why) => {
                let model = TEXTS.at("model");
                let (text, code) = match why.kind {
                    Kind::Stopped => ("Stopped.", "stopped"),
                    Kind::TooLong(_) => (model.at("too_long").words(), "context"),
                    _ => (model.at("no_answer").words(), "model"),
                };
                let (text, code) = (text.into(), code.into());
                if why.kind != Kind::Stopped {
                    self.ended.failure = Some(why);
                }
                let (passing, busy) = (false, false);
                self.tell(Message::ModelError {
                    request,
                    id,
                    text,
                    code,
                    passing,
                    busy,
                });
                return;
            }
        };
        self.ended.failure = None;
        if question.is_the_reply {
            self.notes(&message, question.began.elapsed());
            self.takes_a_step(); // before the engine reads which calls it makes
            let own = self.own_reply(&message);
            let is_beyond = own.as_ref().is_some_and(|args| {
                let reply = args
                    .get("reply")
                    .and_then(Value::as_str)
                    .unwrap_or_default();
                args.keys().any(|name| name != "reply") || reply.chars().count() > question.takes
            });
            self.ended.again = None;
            if question.only_answers || is_beyond {
                let repeats = |args: &Args| args.get("repeat").and_then(Value::as_u64) > Some(1);
                self.ended.again = own.filter(repeats);
                in_words(&mut message);
            }
        }
        self.tell(Message::ModelResult {
            request,
            id,
            response: completion(&message),
        });
    }

    /// The arguments of a lone call that holds the reply, when they are ones that it takes.
    fn own_reply(&self, message: &Value) -> Option<Args> {
        let [call] = message["tool_calls"].as_array()?.as_slice() else {
            return None;
        };
        let function = &call["function"];
        let tool = self
            .works
            .calls
            .tool(REPLIES)
            .filter(|_| function["name"] == REPLIES)?;
        tool.check(&arguments(function)?).ok()
    }

    /// Notes an answer to the request itself, and not to a summary.
    fn notes(&mut self, message: &Value, took: Duration) {
        self.is_told = false;
        let turn = &mut *self.turn;
        (turn.has_answered, turn.has_written) = (true, true);
        let count = |value: &Value| value.as_u64();
        let seconds = took.as_secs_f64();
        let mut line = json!({"step": turn.answers, "seconds": hundredths(seconds)});
        for (name, value) in [
            ("prompt_tokens", count(&message["usage"]["prompt_tokens"])),
            (
                "completion_tokens",
                count(&message["usage"]["completion_tokens"]),
            ),
            ("reused_tokens", count(&message["timings"]["cache_n"])),
        ] {
            if let Some(value) = value {
                line[name] = value.into();
            }
        }
        if let Some(counted) = count(&message["usage"]["prompt_tokens"]) {
            turn.counted.push((counted, turn.estimate));
        }
        let audit = self.works.calls.audit;
        audit.record("model_call", line);
        if message["finish_reason"] == "length" {
            let tokens = self.works.calls.setup.limits.reply_tokens;
            audit.record("reply_limit", json!({"tokens": tokens}));
        }
        let calls = message["tool_calls"]
            .as_array()
            .map_or(&[][..], Vec::as_slice);
        let words = text(message, "content");
        self.wrote = match calls.first() {
            Some(call) if words.is_empty() => raw_reply(&call["function"]).unwrap_or_default(),
            _ => words.into(),
        };
        self.called = calls
            .last()
            .map(|it| text(&it["function"], "name").into())
            .unwrap_or_default();
        let thought = text(message, "reasoning_content").trim();
        turn.thought = thought.chars().take(MOST_THOUGHT).collect();
        if let Some(keeps) = self.works.keeps {
            let is_overheard = turn.request.outside.contains("pc_audio");
            keeps.answer(message, turn.answers, seconds, is_overheard);
        }
        turn.answers += 1;
        turn.idle += 1; // until a call of it brings something new
        if !calls.is_empty() {
            turn.next_message(calls.len());
        }
    }

    fn event(&mut self, event: &Value) {
        let words = text(event, "text");
        match text(event, "type") {
            // Nothing that was written before a stop, or before the user's newest words, is said after.
            "say" if self.stopping.is_none() && self.unread.is_empty() => self.says_words(words),
            "answering" => {
                self.said.clear();
                if self.before.is_empty() {
                    self.begins = None;
                }
                self.works.hears.answering();
            }
            "hush" => {
                self.no_answer();
                self.works.hears.hush();
            }
            "quiet" => self.works.hears.quiet(),
            "call" => {
                let row = (
                    text(event, "id").into(),
                    text(event, "name").into(),
                    event["args"].clone(),
                );
                self.shown.push(row);
                self.no_answer();
            }
            "result" => self.answered_itself(event),
            // What is looked up for words that were changed since is not said either.
            "working" if !self.unread.is_empty() || self.works.hears.is_spoken_over() => {}
            "working" => {
                let request = &self.turn.request;
                let is_own = !request.foreign && !matches!(&*request.noted, "timed_out" | "closed");
                if is_own && !request.scheduled {
                    self.is_told = self.works.hears.narrate(text(event, "line"));
                    let mut line =
                        json!({"op": event["name"], "text": event["line"], "said": self.is_told});
                    if !self.turn.outside.is_empty() {
                        line["outside"] = (*self.turn.outside).into();
                    }
                    self.record("narrated", line);
                }
            }
            "compacted" if event["failed"] == true => {
                self.record("request_summary_failed", json!({"before": event["before"]}));
            }
            "compacted" => {
                let line =
                    json!({"before": event["before"], "after": event["after"], "of": event["of"]});
                self.record("request_compacted", line);
            }
            "plan" => self.turn.idle = 0, // the list changed: the request is going somewhere
            _ => {}
        }
    }

    fn record(&self, event: &str, line: Value) {
        self.works.calls.audit.record(event, line);
    }

    fn says_words(&mut self, words: &str) {
        let words = words.replace(crate::endings::mark(), "");
        let words = words.trim();
        if words.is_empty() {
            return;
        }
        self.cues.settle();
        self.said.push(words.into());
        self.works.hears.say(words);
        let raw = self
            .raw
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .so_far();
        if let Some(at) = raw.rfind(words) {
            let begins = *self.begins.get_or_insert(at);
            let part = raw.get(begins..at + words.len()).unwrap_or(words);
            self.works.hears.draft(&format!("{}{part}", self.before));
        }
    }

    /// Keeps what was said of an answer that was none after all.
    fn no_answer(&mut self) {
        if !self.said.is_empty() {
            let words = std::mem::take(&mut self.said).join(" ");
            self.record(
                "spoken_before_tool_call",
                json!({"text": crate::tool::audited(&words)}),
            );
        }
        (self.before, self.begins) = (String::new(), None);
    }

    /// Keeps the result of a call that the engine answered by itself.
    fn answered_itself(&mut self, event: &Value) {
        let (id, name) = (text(event, "id"), text(event, "name"));
        if let Some(at) = self.here.iter().position(|here| here == id) {
            self.here.remove(at);
            return;
        }
        let at = self.shown.iter().position(|row| row.0 == id);
        let row = at.map(|at| self.shown.remove(at));
        if row.is_none() && event["outcome"] != "blocked" {
            return;
        }
        let args = row.as_ref().map_or(json!({}), |row| row.2.clone());
        let tool = self.works.calls.tool(name);
        let (is_ok, reason) = (event["ok"] == true, text(event, "reason"));
        if !is_ok {
            self.refused(name, reason, &args, text(event, "text"));
        } else if name == "use_tools" && row.is_some() {
            self.record("tools_loaded", json!({"groups": args["groups"]}));
        }
        let has_tried = if tool.is_some() {
            reason != "denied"
        } else {
            !is_ok
        };
        if has_tried && !GO_ON.contains(&name) {
            let name = tool.map_or("unknown operation", |_| name);
            self.turn.actions.push(format!("{name} -> not done"));
        }
        if let Some(keeps) = self.works.keeps {
            keeps.result(id, name, text(event, "text"), is_ok, crate::tool::OWN);
        }
    }

    fn refused(&self, name: &str, reason: &str, args: &Value, words: &str) {
        let is_known = self.works.calls.tool(name).is_some();
        let (event, line) = match reason {
            "steered" => return,
            _ if !is_known => {
                let named = if jarvis_secrets::is_plain_name(name) {
                    format!(" '{name}'")
                } else {
                    String::new()
                };
                (
                    "tool_denied",
                    json!({"reason": format!("unknown operation{named}")}),
                )
            }
            "invalid_arguments" => (
                "tool_rejected",
                json!({"reason": crate::tool::audited(&jarvis_secrets::masked(words))}),
            ),
            "duplicate" => {
                let args = args.as_object().cloned().unwrap_or_default();
                let args = self.works.calls.logged(name, &args);
                ("tool_repeated", json!({"args": args}))
            }
            "limit" => {
                let limit = self.works.calls.setup.limits.max_tool_calls;
                self.record("tool_budget", json!({"limit": limit}));
                return;
            }
            "denied" => {
                let groups = jarvis_operations::groups(&self.works.calls.setup.tools);
                let own = groups
                    .iter()
                    .find(|group| group.tools.iter().any(|one| one == name));
                (
                    "tool_not_offered",
                    json!({"group": own.map_or("core", |group| group.name)}),
                )
            }
            _ => ("tool_denied", json!({"reason": reason})),
        };
        let mut whole = json!({"op": name});
        for (name, value) in line.as_object().into_iter().flatten() {
            whole[name] = value.clone();
        }
        self.record(event, whole);
    }

    /// Keeps what the engine decided by itself, with the words it was about.
    fn audited(&mut self, event: &Value) {
        let words = crate::tool::audited(&self.wrote).to_owned();
        match text(event, "event") {
            "tool_outcome" => {
                if event["op"] == REPLIES && event["outcome"] == "denied" {
                    self.record(
                        "tool_rejected",
                        json!({"op": REPLIES, "reason": event["reason"]}),
                    );
                    self.no_answer();
                }
            }
            "answer_sent_back" => match text(event, "why") {
                "claim" => self.record("claimed_without_action", json!({"text": words})),
                "unlooked" => self.record("reply_unlooked", json!({"text": words})),
                _ => {
                    self.record("call_cut", json!({"op": self.called, "kept": false}));
                    self.turn
                        .actions
                        .push(format!("{} -> not done", self.called));
                }
            },
            "answer_replaced" => self.record("claim_replaced", json!({"text": words})),
            "answer_went_on" => {
                let chars = self.wrote.chars().count();
                self.record(
                    "reply_went_on",
                    json!({"part": event["part"], "chars": chars}),
                );
                self.goes_on = true;
                if let Some(begins) = self.begins {
                    let raw = self
                        .raw
                        .lock()
                        .unwrap_or_else(PoisonError::into_inner)
                        .so_far();
                    self.before += raw.get(begins..).unwrap_or_default();
                    self.begins = Some(0);
                }
            }
            name => {
                let Some(fields) = DECISIONS[name].as_array() else {
                    return; // the audit log has only what the engine may decide
                };
                let mut kept = Map::new();
                for field in fields.iter().filter_map(Value::as_str) {
                    match &event[field] {
                        Value::String(words) => {
                            kept.insert(field.into(), crate::tool::audited(words).into());
                        }
                        value @ (Value::Number(_) | Value::Bool(_)) => {
                            kept.insert(field.into(), value.clone());
                        }
                        _ => {}
                    }
                }
                self.record(name, kept.into());
            }
        }
    }
}

/// A name for one thing that the engine is told.
fn random() -> String {
    bytes::random::<4>()
        .map(|random| bytes::hex(&random))
        .unwrap_or_default()
}

/// The names of the tools that a question offers.
fn named(tools: &Value) -> Vec<String> {
    let tools = tools.as_array().into_iter().flatten();
    let names = tools.map(|it| text(&it["function"], "name").into());
    names.collect()
}

/// These tools in Jarvis's own order, which the server read them in before. Where groups can be asked
/// for, the core comes first, so what was there stays the start.
fn in_order(setup: &Setup, names: &[String]) -> Value {
    let own = setup.tools.iter().filter(|tool| names.contains(&tool.name));
    let mut own: Vec<_> = own.collect();
    if setup.limits.is_routed && setup.tools.iter().any(|tool| tool.name == "use_tools") {
        let groups = groups(&setup.tools);
        own.sort_by_key(|tool| groups.iter().position(|it| it.tools.contains(&tool.name)));
    }
    own.into_iter().map(Operation::schema).collect()
}

/// What the engine asks the model first for a `start`, which is not asked. None: it asks nothing.
pub(crate) fn first_question(setup: &Setup, start: Value) -> Option<Value> {
    let request = text(&start, "request").to_owned();
    let start: Start = serde_json::from_value(start).ok()?;
    let (says, said) = channel();
    let engine = Arc::new(Engine::new({
        let says = Mutex::new(says.clone());
        move |message| {
            let says = says.lock().unwrap_or_else(PoisonError::into_inner);
            let _ = says.send(Some(message));
        }
    }));
    let runs = engine.clone();
    thread::spawn(move || {
        let run = || runs.run(start).ok();
        let _ = catch_unwind(AssertUnwindSafe(run));
        let _ = says.send(None);
    });
    while let Ok(Some(mut said)) = said.recv() {
        if text(&said, "type") == "model_call" {
            let mut body = said["body"].take();
            body["tools"] = in_order(setup, &named(&body["tools"]));
            let _ = engine.tell(Message::Stop { request });
            return Some(body);
        }
    }
    None
}

/// To two decimals, as Python rounds.
pub(crate) fn hundredths(seconds: f64) -> f64 {
    format!("{seconds:.2}").parse().unwrap_or(seconds)
}

pub(crate) fn arguments(function: &Value) -> Option<Value> {
    match &function["arguments"] {
        Value::String(words) => serde_json::from_str(words).ok(),
        given => Some(given.clone()),
    }
}

/// The reply in a call as it was written, also when it was cut.
fn raw_reply(function: &Value) -> Option<String> {
    let Some(args) = arguments(function) else {
        return partial_reply(text(function, "arguments"));
    };
    args["reply"].as_str().map(str::to_owned)
}

/// Makes an answer that came in the reply's own call the words that it is.
fn in_words(message: &mut Value) {
    let reply = match message["tool_calls"].as_array().map(Vec::as_slice) {
        Some([call]) if call["function"]["name"] == REPLIES => raw_reply(&call["function"]),
        _ => None,
    };
    if let (Some(reply), Some(whole)) = (reply, message.as_object_mut()) {
        whole.remove("tool_calls");
        whole.insert("content".into(), reply.into());
        if whole.get("finish_reason").is_none_or(|why| why != "length") {
            whole.insert("finish_reason".into(), "stop".into());
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Hears the lines about a model that loads. The first answer comes after so many of them.
    struct Hearing<'a> {
        said: Mutex<Vec<&'static str>>,
        cues: &'a Cues,
        answers_after: usize,
    }

    impl Hearing<'_> {
        fn note(&self, line: &'static str) {
            let mut said = self.said.lock().unwrap();
            said.push(line);
            if said.len() == self.answers_after {
                self.cues.state.lock().unwrap().0 = true;
            }
        }
    }

    impl Hears for Hearing<'_> {
        fn waking(&self) {
            self.note("waking");
        }

        fn still_waiting(&self) {
            self.note("still waiting");
        }
    }

    #[test]
    fn a_model_that_loads_for_long_gets_one_more_line() {
        for (answers_after, lines) in [(1, &["waking"][..]), (2, &["waking", "still waiting"])] {
            let cues = Cues::default();
            let hears = Hearing {
                said: Mutex::default(),
                cues: &cues,
                answers_after,
            };
            cues.say(&hears, Duration::from_millis(5));
            assert_eq!(*hears.said.lock().unwrap(), lines);
        }
    }
}
