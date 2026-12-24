//! A request of the user from their words to the reply, with all that is kept of it (`Agent.handle` of
//! `jarvis/agent/loop.py`). The engine works it out (`run.rs`).

use std::{
    path::Path,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::{Duration, Instant},
};

use jarvis_gate::{Args, Request};
use jarvis_logs::Labels;
use jarvis_operations::{Front, Voice};
use jarvis_program::{log, words::fill};
use jarvis_records::{
    bytes, new_session,
    transcript::{OWN, Shown, Transcript},
};
use jarvis_services::{Mode, Place, mode};
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use jarvis_tools_memory::recall_limit;
use rustix::time::{ClockId, clock_gettime};
use serde_json::{Map, Value, json};

use crate::{
    audit::{Audit, rules},
    calls::Calls,
    conversation::{self, Conversation},
    endings,
    fit::Fits,
    gate::Rules,
    groups::go_on,
    limits::Limits,
    model::Model,
    notes,
    room::fixed,
    run::{Ended, Hears, Keeps, Works},
    setup::{Setup, section},
    shared::Shared,
    shortcuts::{self, Reach},
    start::Asked,
    talk::{Talk, Tools, as_said, given, kept, note, remembered, today},
    tool::{Desk, GATE, Group, Nobody, audited},
    turn::{Turn, saw},
};

const SEARCHES_MEMORY: &str = "memory_search";
/// What the memories are called in a request once others may have written some.
const FROM_BEFORE: &str = "transcript";
/// Of the time for the memories, what the answer needs to come back.
const ANSWERS: Duration = Duration::from_millis(30);
/// Letters of a reply that is said more than once.
const MOST_SAID: usize = 2000;

/// Who has Jarvis change its mode, for a front whose requests follow it.
pub trait Modes: Sync {
    fn current(&self) -> Mode;

    /// Leaves coding mode when nobody used it for long. Before a request, whose `mark` it lets go for that.
    fn rest(&self, _tell: &dyn Fn(&str), _mark: &Mark<'_>) {}

    /// Puts Jarvis in a mode, and tells the user first when that takes long. The mark of the request that
    /// asks is let go meanwhile. It is held again before another switch can begin. An error is what the
    /// user is told.
    fn switch(&self, to: Mode, tell: &dyn Fn(&str), mark: &Mark<'_>) -> Result<(), String>;

    /// Notes that the mode was used just now.
    fn used(&self) {}
}

/// The tools of a conversation, by the settings of a mode.
pub type Groups<'a> = dyn Fn(&Map<String, Value>, &Place, &str) -> Vec<Box<dyn Group>> + Sync + 'a;
/// Who answers the questions of a request in a mode, by the request's name in the logs.
pub type Models<'a> = dyn Fn(&Setup, &str) -> Result<Box<dyn Model + Send>, String> + Sync + 'a;

/// Jarvis, as one front of this program has it.
pub struct Jarvis<'a> {
    pub front: Front,
    pub place: &'a Place,
    /// As they were read.
    pub settings: &'a Map<String, Value>,
    pub version: &'a str,
    /// What the audit log calls this program's part.
    pub part: String,
    pub toolbox: Arc<Toolbox>,
    pub groups: &'a Groups<'a>,
    pub models: &'a Models<'a>,
    pub modes: &'a dyn Modes,
    /// What a running voice service has.
    pub voice: Voice,
    /// Where the lines of a request go in Jarvis's own log.
    pub logs: Option<&'a (dyn Fn(Labels) -> log::Place + Sync)>,
}

/// What the user asks, and how it came.
#[derive(Clone, Debug, Default)]
pub struct Wish {
    pub words: String,
    /// What the logs call the request. Empty for a new name.
    pub name: String,
    /// The recording of a microphone, by its name, and what a check of its echo found.
    pub recording: String,
    pub echo: String,
    /// What PC audio did around it. None where nobody listens to that.
    pub beside: Option<Beside>,
    /// Whether plain words may do without the model.
    pub commands: Reach,
}

/// What PC audio did around words that a microphone heard.
#[derive(Clone, Copy, Debug)]
pub struct Beside {
    /// It played so shortly before that the words may be its own, so nothing serious is done for them.
    pub overlap: bool,
    /// The seconds since it last said the wake word.
    pub wake_gap_s: Option<f64>,
}

impl Wish {
    pub fn of(words: &str) -> Self {
        Self {
            words: words.into(),
            ..Self::default()
        }
    }

    /// The line of the audit log that begins the request.
    fn told(&self) -> Value {
        let mut line = json!({"text": self.words, "origin": OWN});
        if !self.recording.is_empty() {
            line["input_recording"] = (*self.recording).into();
        }
        if let Some(beside) = self.beside {
            line["pc_overlap"] = beside.overlap.into();
            line["pc_wake_gap_s"] = beside.wake_gap_s.into();
        }
        if self.beside.is_some() || !self.echo.is_empty() {
            line["pc_echo"] = (*self.echo).into();
        }
        line
    }
}

/// The reply, and how the request ended: `completed`, `failed` or `stopped`.
#[derive(Debug, PartialEq)]
pub struct Reply {
    pub text: String,
    pub outcome: &'static str,
}

/// Keeps the messages of a request in its session.
struct Session {
    transcript: Option<Transcript>,
    mode: Mutex<Mode>,
}

impl Session {
    fn is_in(&self, mode: Mode) {
        *self.mode.lock().unwrap_or_else(PoisonError::into_inner) = mode;
    }

    /// A transcript never stops a request.
    fn keep(&self, write: impl FnOnce(&Transcript) -> anyhow::Result<()>) {
        if let Some(Err(error)) = self.transcript.as_ref().map(write) {
            log::Event::new(
                log::Level::Warning,
                "agent.transcript.unwritten",
                "A line of the session was lost",
            )
            .error(format_args!(
                "{:?}",
                error
                    .downcast_ref::<std::io::Error>()
                    .map(std::io::Error::kind)
            ))
            .write();
        }
    }
}

impl Keeps for Session {
    fn answer(&self, message: &Value, step: u64, seconds: f64, is_overheard: bool) {
        let mode = *self.mode.lock().unwrap_or_else(PoisonError::into_inner);
        let took = Duration::try_from_secs_f64(seconds).unwrap_or_default();
        self.keep(|it| it.answer_in(mode.name(), message, step, took, is_overheard));
    }

    fn result(&self, call: &str, tool: &str, text: &str, is_ok: bool, origin: &str) {
        let shown = Shown {
            name: tool,
            text,
            ok: is_ok,
            origin,
        };
        self.keep(|it| it.result(call, &shown));
    }

    fn added(&self, words: &str) {
        self.keep(|it| it.added(words));
    }
}

/// How many characters of outside text a request keeps, for the gate to tell what they name.
fn kept_of_outside() -> usize {
    let most = GATE["compared"]["heard"].as_u64().unwrap_or_default();
    usize::try_from(most).unwrap_or(usize::MAX)
}

fn random<const N: usize>() -> String {
    bytes::random::<N>()
        .map(|random| bytes::hex(&random))
        .unwrap_or_default()
}

/// A name for a program's part in the audit log.
pub fn new_part() -> String {
    random::<8>()
}

impl Jarvis<'_> {
    /// What a request works with in a mode. An error says what of the settings cannot be used.
    pub fn setup(&self, mode: Mode) -> Result<Setup, String> {
        Setup::of(
            self.front,
            mode,
            false,
            self.settings,
            self.place,
            self.version,
            &self.voice,
        )
    }

    /// A conversation in the mode Jarvis is in. An error says what of the settings cannot be used.
    pub fn talk(&self) -> Result<Talk, String> {
        let mut talk = Talk::new(self.limits(self.settings).memory_idle_s);
        let channels = &self.settings["channels"];
        if self.front == Front::Voice && channels["shared"] == true {
            let idle = channels["outside_idle_s"].as_f64().unwrap_or_default();
            let shared = Shared::new(Path::new(&self.place.state), idle);
            shared.adopt();
            talk.shared = Some(shared);
        }
        self.follow(&mut talk)?;
        self.reads(&mut talk, false, &self.audit(String::new(), None));
        Ok(talk)
    }

    /// The limits of this front in some settings.
    fn limits(&self, values: &Map<String, Value>) -> Limits {
        let empty = Map::new();
        let section = values[section(self.front)].as_object();
        Limits::of(section.unwrap_or(&empty), 0)
    }

    /// The answer to a request that comes after the user chose another profile: this program still has the
    /// folders of the one it was started in, so the model is not asked and nothing is kept.
    pub fn stale(&self, chosen: &str, running: &str) -> String {
        let why = json!({"reason": "environment changed", "running": running, "chosen": chosen});
        self.audit(String::new(), None)
            .record("request_refused", why);
        let with = [("chosen", chosen), ("running", running)];
        fill(endings::said("stale"), &with)
    }

    /// Forgets a conversation, and with it all that its tools keep and run.
    pub fn forget(&self, talk: &mut Talk) {
        self.forgets(talk, &self.audit(String::new(), None));
    }

    fn forgets(&self, talk: &mut Talk, audit: &Audit<'_>) {
        let session = &talk.conversation.session;
        if self.keeps_transcripts() && !session.is_empty() {
            let keeps = self.session(session);
            keeps.keep(Transcript::cleared);
        }
        talk.conversation.clear();
        self.reset(talk);
        audit.record("memory_cleared", json!({}));
        if let Some(shared) = &mut talk.shared {
            shared.replace(&mut talk.conversation);
        }
    }

    /// Lets go of a conversation that nobody goes on with here: what its tools run ends.
    pub fn closes(&self, talk: &mut Talk) {
        self.reset(talk);
    }

    fn reset(&self, talk: &mut Talk) {
        talk.introduced.clear();
        for (mode, tools) in std::mem::take(&mut talk.tools) {
            if let Some(setup) = talk.made.iter().find(|setup| setup.mode == mode) {
                let desk = self.desk(setup, String::new(), Stop::default());
                tools.iter().for_each(|group| group.over(&desk));
            }
        }
    }

    /// Puts a conversation into the mode that holds now. What runs on for it in the other one ends.
    pub(crate) fn follow(&self, talk: &mut Talk) -> Result<Arc<Setup>, String> {
        let mode = self.modes.current();
        if let Some(now) = talk.now.as_ref().filter(|now| now.mode == mode) {
            return Ok(now.clone());
        }
        let setup = match talk.made.iter().find(|setup| setup.mode == mode) {
            Some(setup) => setup.clone(),
            None => Arc::new(self.setup(mode)?),
        };
        if let Some(before) = talk.now.replace(setup.clone()) {
            let tools = talk.tools.iter().find(|(mode, _)| *mode == before.mode);
            if let Some((_, tools)) = tools {
                let desk = self.desk(&before, String::new(), Stop::default());
                tools.iter().for_each(|group| group.left(&desk));
            }
        }
        if !talk.made.iter().any(|made| made.mode == mode) {
            talk.made.push(setup.clone());
        }
        Ok(setup)
    }

    fn desk(&self, setup: &Setup, request: String, stop: Stop) -> Desk {
        Desk {
            toolbox: self.toolbox.clone(),
            place: self.place.clone(),
            values: setup.values.clone(),
            limits: setup.limits.clone(),
            channel: self.front.channel(),
            offered: setup.tools.iter().map(|tool| tool.name.clone()).collect(),
            version: self.version.into(),
            request,
            stop,
        }
    }

    /// The tools of a mode, for a conversation in a session. They go on with what those of the other mode
    /// know.
    fn tools(&self, talk: &mut Talk, setup: &Setup) -> Tools {
        let at = talk.tools.iter().position(|(mode, _)| *mode == setup.mode);
        let mut tools = match at {
            Some(at) => talk.tools.remove(at).1,
            None => {
                let session = &talk.conversation.session;
                let name = if session.is_empty() {
                    random::<8>()
                } else {
                    session.clone()
                };
                (self.groups)(&setup.values, self.place, &name)
            }
        };
        if let Some((_, before)) = talk.tools.first() {
            go_on(&mut tools, before);
        }
        tools
    }

    fn keeps_transcripts(&self) -> bool {
        self.settings["privacy"]["transcripts"] == true
    }

    fn session(&self, session: &str) -> Session {
        let is_kept = self.keeps_transcripts() && !session.is_empty();
        let state = Path::new(&self.place.state);
        Session {
            transcript: is_kept
                .then(|| Transcript::on_pc(state, session, self.front.name()).ok())
                .flatten(),
            mode: Mutex::new(Mode::Normal),
        }
    }

    pub(crate) fn audit<'a>(
        &self,
        request: String,
        hears: Option<&'a (dyn Fn(&Value) + Sync)>,
    ) -> Audit<'a> {
        let mut tags = json!({"via": self.front.name()});
        if !self.part.is_empty() {
            tags["session"] = (*self.part).into();
        }
        Audit {
            state: Path::new(&self.place.state).into(),
            rules: rules(&self.settings["privacy"]),
            tags: tags.as_object().cloned().unwrap_or_default(),
            request,
            hears,
        }
    }

    fn log(&self, request: &str, session: &str) -> Option<log::Place> {
        let source = match self.front {
            Front::Voice => "mic",
            _ => "typed",
        };
        self.logs.map(|place| {
            place(Labels {
                request: request.into(),
                session: session.into(),
                channel: self.front.name().into(),
                source: source.into(),
                ..Labels::default()
            })
        })
    }

    /// Answers what the user asks.
    pub fn answer(
        &self,
        talk: &mut Talk,
        wish: &Wish,
        hears: &dyn Hears,
        stop: &Stop,
    ) -> Result<Reply, String> {
        let words = &*wish.words;
        let recorded = |event: &Value| hears.recorded(event);
        let name = if wish.name.is_empty() {
            random::<4>()
        } else {
            wish.name.clone()
        };
        let audit = self.audit(name, hears.records().then_some(&recorded));
        log::write_to(self.log(&audit.request, ""));
        let mark = Mark {
            place: self.place,
            stop,
            audit: &audit,
            held: Mutex::default(),
        };
        mark.hold();
        self.modes.rest(&|line| hears.says(line), &mark);
        let when = today();
        let mut before: Option<(Turn, Session)> = None;
        loop {
            let setup = self.follow(talk)?;
            audit.record("request", wish.told());
            let (before_it, keeps) = match before.take() {
                Some((turn, keeps)) => (Some(turn), keeps),
                None => (None, self.opened(talk, words, &audit, &setup)),
            };
            keeps.is_in(setup.mode);
            log::write_to(self.log(&audit.request, &talk.conversation.session));
            hears.session(if self.keeps_transcripts() {
                &talk.conversation.session
            } else {
                ""
            });
            let asked = Words {
                words,
                when,
                overlap: wish.beside.is_some_and(|it| it.overlap),
                commands: wish.commands,
            };
            let tools = self.tools(talk, &setup);
            let round = Round {
                jarvis: self,
                setup: &setup,
                tools: &tools,
                audit: &audit,
                keeps: &keeps,
                hears,
                stop,
                mark: &mark,
            };
            let done = round.answer(talk, &asked, before_it);
            talk.tools.push((setup.mode, tools));
            match done? {
                Came::Over(reply, turn) => {
                    if turn.forgets {
                        self.forgets(talk, &audit);
                    }
                    self.modes.used();
                    return Ok(reply);
                }
                Came::Switched(turn) => before = Some((*turn, keeps)),
            }
        }
    }

    /// Brings a conversation up to date: with its file, and with what is forgotten by now.
    pub(crate) fn fresh(&self, talk: &mut Talk, needs_session: bool, audit: &Audit<'_>) {
        if talk.expire() {
            self.reset(talk);
            audit.record("memory_expired", json!({}));
        }
        self.reads(talk, needs_session, audit);
    }

    /// Reads the file of a conversation again, if somebody else changed it.
    fn reads(&self, talk: &mut Talk, needs_session: bool, audit: &Audit<'_>) {
        let Some(shared) = &mut talk.shared else {
            return;
        };
        let read = shared.pull(&mut talk.conversation, needs_session);
        if read.is_another || read.dropped > 0 {
            self.reset(talk);
        }
        if let Some(turns) = read.turns {
            audit.record("conversation_read", json!({"turns": turns}));
        }
        if read.dropped > 0 {
            audit.record("outside_expired", json!({"turns": read.dropped}));
        }
    }

    /// Keeps a conversation in its file after a request.
    fn keeps(&self, talk: &mut Talk, audit: &Audit<'_>) {
        let Some(shared) = &mut talk.shared else {
            return;
        };
        if let Some(merged) = shared.push(&mut talk.conversation) {
            if merged.is_another {
                self.reset(talk);
            }
            audit.record("conversation_merged", json!({"turns": merged.turns}));
        }
    }

    /// Brings a conversation up to date for a request, and keeps the request in its session.
    fn opened(&self, talk: &mut Talk, words: &str, audit: &Audit<'_>, setup: &Setup) -> Session {
        self.fresh(talk, self.keeps_transcripts(), audit);
        let session = &mut talk.conversation.session;
        if self.keeps_transcripts() && session.is_empty() {
            *session = new_session().unwrap_or_default();
        }
        self.lists_earlier(talk, setup);
        let keeps = self.session(&talk.conversation.session);
        keeps.keep(|it| it.request(words, &[]));
        keeps
    }

    /// The list of earlier sessions for the instructions. It stays as it is while the conversation goes
    /// on, so that what the server read stays right.
    pub(crate) fn lists_earlier(&self, talk: &mut Talk, setup: &Setup) {
        let session = &talk.conversation.session;
        if !talk
            .earlier
            .as_ref()
            .is_some_and(|known| known.0 == *session)
        {
            talk.earlier = Some((session.clone(), setup.earlier(self.place, session)));
        }
    }

    /// The prompt with all that follows it.
    pub(crate) fn instructions(&self, talk: &Talk, setup: &Setup) -> String {
        let earlier = talk.earlier.as_ref().map_or("", |(_, earlier)| earlier);
        let today = jiff::ZonedDateTime::now().date();
        setup.instructions(self.place, today) + earlier
    }
}

/// What the user asks, and when they did.
struct Words<'a> {
    words: &'a str,
    when: f64,
    overlap: bool,
    commands: Reach,
}

/// The mark that a request is being answered, which no change of the mode cuts.
pub struct Mark<'a> {
    place: &'a Place,
    stop: &'a Stop,
    /// Of the request.
    pub(crate) audit: &'a Audit<'a>,
    held: Mutex<Option<mode::Held>>,
}

impl Mark<'_> {
    fn held(&self) -> MutexGuard<'_, Option<mode::Held>> {
        self.held.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn hold(&self) {
        let mut held = self.held();
        if held.is_none() {
            let mark = mode::answering(self.place, &|| self.stop.is_set());
            *held = mark.ok().flatten();
        }
    }

    pub(crate) fn is_stopped(&self) -> bool {
        self.stop.is_set()
    }

    /// For a change of the mode that the request itself asked for.
    pub fn let_go(&self) {
        *self.held() = None;
    }
}

/// How the answer in one mode ended.
enum Came {
    Over(Reply, Box<Turn>),
    /// It is to be answered in another mode.
    Switched(Box<Turn>),
}

/// What the model reads before a request, and what it reads beside it.
struct Begins {
    instructions: String,
    language: String,
    /// What long-term memory holds on the request, once it was asked.
    beside: Option<String>,
}

/// A request as one mode answers it.
struct Round<'a> {
    jarvis: &'a Jarvis<'a>,
    setup: &'a Setup,
    tools: &'a Tools,
    audit: &'a Audit<'a>,
    keeps: &'a Session,
    hears: &'a dyn Hears,
    stop: &'a Stop,
    mark: &'a Mark<'a>,
}

impl Round<'_> {
    fn answer(
        &self,
        talk: &mut Talk,
        asked: &Words<'_>,
        before: Option<Turn>,
    ) -> Result<Came, String> {
        let (jarvis, setup) = (self.jarvis, self.setup);
        let desk = jarvis.desk(setup, self.audit.request.clone(), self.stop.within());
        self.tools.iter().for_each(|group| group.heard(asked.words));
        let rules = Rules::of(&Value::Object(setup.values.clone()), jarvis.place)
            .map_err(|error| error.to_string())?;
        let model = (jarvis.models)(setup, &self.audit.request)?;
        let instructions = jarvis.instructions(talk, setup);
        talk.ahead.known = Some((instructions.clone(), setup.mode));
        talk.fixed = fixed(&instructions, &setup.tools);
        talk.makes_room(&setup.limits);
        let seen = talk.conversation.fitted();
        let has_switched = before.is_some();
        let mut turn = self.begun(talk, asked, before, &seen, &rules);
        let switch = |to: &str| {
            let to = if to == "coding" {
                Mode::Coding
            } else {
                Mode::Normal
            };
            self.mark.let_go();
            let tell = |line: &str| self.hears.says(line);
            let done = jarvis.modes.switch(to, &tell, self.mark);
            self.mark.hold();
            done
        };
        let works = Works {
            calls: Calls {
                setup,
                groups: self.tools,
                desk: &desk,
                rules: &rules,
                audit: self.audit,
                switch: &switch,
                has_switched,
            },
            model: &*model,
            hears: self.hears,
            keeps: Some(self.keeps),
            log: log::place(),
        };
        let persona = Path::new(&jarvis.place.state).join("persona.json");
        let mut begins = Begins {
            instructions,
            language: notes::language(&persona),
            beside: None,
        };
        let (mut done, ran) = self.plain(&works, &mut turn, asked).unzip();
        let mut text = loop {
            let done = done.take().filter(|answer| !answer.is_empty());
            let mut ended = None;
            if done.is_none() {
                if begins.beside.is_none() {
                    let left = Duration::try_from_secs_f64(turn.left()).unwrap_or_default();
                    talk.ahead.is_over(self.stop, left);
                    let beside = recalled(&works, &mut turn, asked.words, &begins.language);
                    begins.beside = Some(beside.trim_matches('\n').into());
                }
                let mut start = self.start(&turn, &seen, talk, asked, &begins);
                if let Some(ran) = &ran {
                    start["ran"] = ran.clone();
                }
                if !self.stop.is_set() {
                    ended = Some(works.run(&mut turn, start));
                }
            }
            talk.learns(&turn);
            if ended.as_ref().is_some_and(|it| !it.switched.is_empty()) {
                return Ok(Came::Switched(turn.into()));
            }
            if let Some(finish) = ended.as_mut().and_then(|it| it.finish.as_mut()) {
                turn.work = match finish["turn"]["work"].take() {
                    Value::Array(work) => work,
                    _ => Vec::new(),
                };
                let chat = &finish["chat"]["data"];
                if setup.limits.is_routed {
                    let loaded = chat["groups"].as_array().into_iter().flatten();
                    let loaded = loaded.filter_map(Value::as_str).map(str::to_owned);
                    turn.loaded = loaded.collect();
                }
                talk.folded(chat, &seen);
            }
            let is_lost = ended.as_ref().is_some_and(|it| it.finish.is_none());
            let text = done.unwrap_or_else(|| self.ending(ended, &mut turn, talk, &seen));
            if turn.is_said || self.stop.is_set() {
                break text;
            }
            // What was said over the request comes before why it has no answer.
            if !text.trim().is_empty() && !self.hears.is_spoken_over() {
                self.hears.say(text.trim());
            }
            // It begins again with words said over that. One that did something would do it again, and
            // one whose engine was lost may find none for ever: there the words are the next request.
            let began = Instant::now();
            let is_over = self.hears.is_spoken_over() || self.hears.until_heard();
            if !is_over || is_lost || !turn.actions.is_empty() || self.stop.is_set() {
                break text;
            }
            turn.goes_on(began.elapsed(), &setup.limits);
        };
        let name = self.close(talk, asked, &text, &mut turn);
        if turn.has_answered {
            let fits = Fits {
                model: &*model,
                limits: &setup.limits,
                audit: self.audit,
                stop: self.stop,
            };
            if let Some(line) = fits.fit(talk) {
                self.hears.condensed(&line);
            }
        }
        // Of a reply that was cut off only what was heard stays, without the work behind the rest.
        if let Some(heard) = self.hears.heard() {
            turn.is_stopped = true;
            self.audit
                .record("reply_cut", json!({"heard": audited(&heard)}));
            self.keeps.keep(|it| it.heard(&heard));
            talk.was_heard(&name, as_said(&heard, true));
            text = heard;
        }
        if !turn.forgets {
            jarvis.keeps(talk, self.audit);
        }
        let outcome = endings::outcome(&turn);
        Ok(Came::Over(Reply { text, outcome }, turn.into()))
    }

    /// Does what the words ask for if they are a plain command.
    fn plain(
        &self,
        works: &Works<'_>,
        turn: &mut Turn,
        asked: &Words<'_>,
    ) -> Option<(String, Value)> {
        let name = self.setup.values["persona"]["name"].as_str();
        let is_offered = |tool: &str| works.calls.tool(tool).is_some();
        let words = (asked.words, name.unwrap_or_default());
        let meant = shortcuts::meant(words.0, words.1, asked.commands, is_offered)?;
        Some(works.plain(turn, meant))
    }

    /// The request as it begins, with what the conversation before it brings into it.
    fn begun(
        &self,
        talk: &mut Talk,
        asked: &Words<'_>,
        before: Option<Turn>,
        seen: &Conversation,
        rules: &Rules,
    ) -> Turn {
        let limits = &self.setup.limits;
        let messages = seen.messages();
        let request = Request {
            words: vec![asked.words.into()],
            keeps: kept_of_outside(),
            overlap: asked.overlap,
            ..Request::default()
        };
        let mut turn = Turn::new(request, limits, remembered(&messages, rules));
        turn.introduced = std::mem::take(&mut talk.introduced);
        Arc::make_mut(&mut turn.given).remembered = given(&messages, self.tools);
        if let Some(before) = before {
            turn.go_on_from(before);
        }
        if !messages.is_empty() {
            note(turn.request(), &talk.conversation);
            turn.loaded = talk.goes_on_with(self.setup);
            if !turn.loaded.is_empty() {
                self.audit
                    .record("tools_kept", json!({"groups": turn.loaded}));
            }
        }
        turn
    }

    /// What the engine is given of it.
    fn start(
        &self,
        turn: &Turn,
        seen: &Conversation,
        talk: &Talk,
        asked: &Words<'_>,
        begins: &Begins,
    ) -> Value {
        // With words that joined it before it went on in this mode.
        let words = std::iter::once(asked.words).chain(turn.added.iter().map(String::as_str));
        let mut parts: Vec<_> = words
            .map(|words| json!({"text": words, "origin": "user"}))
            .collect();
        let beside = begins.beside.as_deref().unwrap_or_default();
        if !beside.trim().is_empty() {
            parts.push(json!({"text": beside, "origin": "own"}));
        }
        let before = talk.before(seen, turn.loaded.clone());
        let session = &talk.conversation.session;
        let is_kept = self.jarvis.keeps_transcripts() && !session.is_empty();
        let asked = Asked {
            request: &self.audit.request,
            session: is_kept.then_some(session),
            parts,
            pictures: Vec::new(),
            instructions: begins.instructions.clone(),
            language: &begins.language,
            is_heard: self.setup.front == Front::Voice,
            seconds: turn.left(),
            thinking: turn.thinking.as_ref(),
        };
        self.setup.start(&before, asked)
    }

    /// Remembers a request that ended, and keeps its reply. One that the model never answered is not
    /// remembered. Returns the name of what is.
    fn close(&self, talk: &mut Talk, asked: &Words<'_>, text: &str, turn: &mut Turn) -> String {
        let took = turn.started.elapsed();
        talk.introduced = std::mem::take(&mut turn.introduced);
        turn.work = if self.setup.limits.keeps_work {
            kept(std::mem::take(&mut turn.work))
        } else {
            Vec::new()
        };
        let mut name = String::new();
        if turn.has_answered || !turn.has_failed {
            name = talk.remember(
                with_added(asked.words, turn),
                as_said(text, turn.is_stopped),
                turn,
                asked.when,
            );
            talk.loaded.clone_from(&turn.loaded);
        }
        let digits = |value: f64, places: usize| -> Value {
            let value: f64 = format!("{value:.places$}").parse().unwrap_or_default();
            value.into()
        };
        let mut line = json!({"text": text, "seconds": digits(took.as_secs_f64(), 2)});
        if turn.is_stopped {
            line["stopped"] = true.into();
        }
        if turn.rate > 0.0 {
            line["rate"] = digits(turn.rate, 1);
        }
        self.audit.record("reply", line);
        self.keeps
            .keep(|it| it.reply_of(text, took, turn.is_stopped));
        name
    }

    /// The words that a request ends with (`_ended` and `_lost` of `engineagent.py`).
    fn ending(
        &self,
        ended: Option<Ended>,
        turn: &mut Turn,
        talk: &mut Talk,
        seen: &Conversation,
    ) -> String {
        let stopped = |turn: &mut Turn| {
            turn.is_stopped = true;
            if self.hears.drafts() {
                endings::stopped(turn)
            } else {
                String::new()
            }
        };
        let Some(ended) = ended else {
            return stopped(turn);
        };
        let Some(finish) = ended.finish else {
            log::Event::new(
                log::Level::Error,
                "engine.lost",
                "The engine ended without an answer, or did not stop",
            )
            .write();
            self.audit.record("engine_lost", json!({"started": true}));
            return match () {
                () if self.stop.is_set() => stopped(turn),
                () if ended.is_late => endings::out_of_time(turn),
                () => endings::lost(turn),
            };
        };
        let text = |name: &str| finish[name].as_str().unwrap_or_default();
        if text("outcome") == "completed" {
            let reply = text("reply");
            let clean = reply.replace(endings::mark(), "");
            let reply = if clean.trim().is_empty() {
                reply
            } else {
                clean.trim()
            };
            turn.is_said = true;
            let Some(args) = &ended.again else {
                return reply.into();
            };
            let every = repeated(args, reply);
            let rest = every.strip_prefix(reply).unwrap_or_default().trim();
            if !rest.is_empty() {
                self.hears.say(rest);
            }
            return every;
        }
        if self.stop.is_set()
            || (!ended.is_late && [text("outcome"), text("code")].contains(&"stopped"))
        {
            // What was shown of the reply may repeat words from outside, too.
            let kept = &finish["turn"];
            let shown = kept["reply"].as_str().filter(|_| kept["spoken"] == true);
            let shown = shown.unwrap_or_default();
            turn.has_written |= !shown.is_empty();
            let words = stopped(turn);
            return if shown.is_empty() {
                words
            } else {
                shown.into()
            };
        }
        if ended.is_late {
            return endings::out_of_time(turn);
        }
        let with = (&self.setup.limits, self.audit);
        match &ended.failure {
            Some(why) => endings::failed(turn, why, self.audit, |turn, counted| {
                talk.overflowed(turn, counted, seen, with)
            }),
            None => endings::without_answer(turn, text("code"), self.audit),
        }
    }
}

/// The words of a request, with those that joined it and that its work does not have.
fn with_added(words: &str, turn: &Turn) -> String {
    let mut all = words.to_owned();
    for added in &turn.added {
        let line = format!("{} {added}", conversation::added());
        let is_there = |message: &Value| {
            let words = message["content"].as_str().unwrap_or_default();
            message["role"] == "user" && words.contains(&**added)
        };
        if !turn.work.iter().any(is_there) {
            all += "\n";
            all += &line;
        }
    }
    all
}

/// What long-term memory holds on the user's words, for this request alone. Nothing when that takes long,
/// or when its tool is switched off.
fn recalled(works: &Works<'_>, turn: &mut Turn, words: &str, language: &str) -> String {
    let Calls { desk, audit, .. } = works.calls;
    if works.calls.tool(SEARCHES_MEMORY).is_none() || words.trim().is_empty() {
        return String::new();
    }
    let within = recall_limit();
    let now = Duration::try_from(clock_gettime(ClockId::Boottime)).unwrap_or_default();
    let until = (now + within.saturating_sub(ANSWERS)).as_secs_f64();
    let args = json!({
        "args": {"words": words, "outside": true, "until": until},
        "whose": "owner",
    });
    let file = Path::new(&desk.place.state).join("memory.sqlite");
    let setting = json!({"file": file, "language": language});
    let said = desk
        .ask("memory_recall", args, setting, within, "memory", Nobody)
        .read("");
    let Some(found) = said.ok().and_then(|said| said.get("done").cloned()) else {
        let line = "Long-term memory gave a request nothing in time";
        log::Event::new(log::Level::Warning, "agent.memory.unread", line).write();
        return String::new();
    };
    let text = found["text"].as_str().unwrap_or_default().to_owned();
    if text.is_empty() {
        return text;
    }
    let mut line = json!({"ids": found["ids"]});
    if found["outside"] == true {
        line["outside"] = true.into();
        if turn.outside.is_empty() {
            turn.outside = FROM_BEFORE.into();
        }
        let request = turn.request();
        request.private = true;
        saw(request, FROM_BEFORE);
    }
    audit.record("memory_recall", line);
    text
}

/// A reply as often as the user asked for it, or as often as fits.
fn repeated(args: &Args, reply: &str) -> String {
    let reply = reply.trim();
    let wanted = args.get("repeat").and_then(Value::as_u64).unwrap_or(1);
    let fits = (MOST_SAID + 1) / (reply.chars().count() + 1);
    let times = usize::try_from(wanted)
        .unwrap_or(usize::MAX)
        .min(fits)
        .max(1);
    vec![reply; times].join(" ")
}
