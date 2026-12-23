//! A request of the user from their words to the reply, with all that is kept of it (`Agent.handle` of
//! `jarvis/agent/loop.py`). The engine works it out (`run.rs`).

use std::{
    path::Path,
    sync::{Arc, Mutex, PoisonError},
    time::Duration,
};

use jarvis_gate::{Args, Request};
use jarvis_logs::{Labels, LogFiles};
use jarvis_operations::Front;
use jarvis_program::log;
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
    endings,
    gate::Rules,
    groups::go_on,
    model::Model,
    notes,
    room::for_memory,
    run::{Hears, Keeps, Works},
    setup::Setup,
    start::{Asked, Before},
    tool::{Desk, GATE, Group, Nobody},
    turn::{Remembered, Turn},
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

    /// Leaves coding mode when nobody used it for long. Before a request.
    fn rest(&self) {}

    /// Puts Jarvis in a mode. The mark of the request that asks is let go meanwhile, and `held` takes it
    /// again before another switch can begin. An error is what the user is told.
    fn switch(&self, to: Mode, held: &dyn Fn()) -> Result<(), String>;

    /// Notes that the mode was used just now.
    fn used(&self) {}
}

/// The tools of a conversation, by the settings of a mode.
pub type Groups = fn(&Map<String, Value>, &Place, &str) -> Vec<Box<dyn Group>>;
/// Who answers the questions of a request in a mode, by the request's name in the logs.
pub type Models<'a> = dyn Fn(&Setup, &str) -> Result<Box<dyn Model>, String> + Sync + 'a;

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
    pub groups: Groups,
    pub models: &'a Models<'a>,
    pub modes: &'a dyn Modes,
    pub files: Option<&'a LogFiles>,
}

/// The reply, and how the request ended: `completed`, `failed` or `stopped`.
#[derive(Debug, PartialEq)]
pub struct Reply {
    pub text: String,
    pub outcome: &'static str,
}

/// Keeps the messages of a request in its session.
struct Session<'a> {
    transcript: Option<Transcript>,
    mode: &'a Mutex<Mode>,
}

impl Session<'_> {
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

impl Keeps for Session<'_> {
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
        )
    }

    /// Answers the words that the user typed. `setup` is that of the mode Jarvis is in.
    pub fn answer(
        &self,
        words: &str,
        setup: Setup,
        hears: &dyn Hears,
        stop: &Stop,
    ) -> Result<Reply, String> {
        let request = random::<4>();
        let is_kept = self.settings["privacy"]["transcripts"] == true;
        let session = if is_kept {
            new_session().unwrap_or_default()
        } else {
            String::new()
        };
        let log = self.files.map(|files| {
            files.place(Labels {
                request: request.clone(),
                session: session.clone(),
                channel: self.front.name().into(),
                source: "typed".into(),
                ..Labels::default()
            })
        });
        log::write_to(log.clone());
        let mark = || {
            mode::answering(self.place, &|| stop.is_set())
                .ok()
                .flatten()
        };
        let held = Mutex::new(mark());
        // It may have changed until the request had its turn. From here on it stays.
        let mode = self.modes.current();
        let mut setup = if setup.mode == mode {
            setup
        } else {
            self.setup(mode)?
        };
        let now = Mutex::new(setup.mode);
        let state = Path::new(&self.place.state);
        let keeps = Session {
            transcript: is_kept
                .then(|| Transcript::on_pc(state, &session, self.front.name()).ok())
                .flatten(),
            mode: &now,
        };
        let tags = json!({"via": self.front.name(), "session": self.part});
        let audit = Audit {
            state: state.into(),
            rules: rules(&self.settings["privacy"]),
            tags: tags.as_object().cloned().unwrap_or_default(),
            request,
            hears: None,
        };
        let mut before: Option<Turn> = None;
        let mut earlier: Vec<Box<dyn Group>> = Vec::new();
        loop {
            audit.record("request", json!({"text": words, "origin": OWN}));
            if before.is_none() {
                keeps.keep(|it| it.request(words, &[]));
            }
            let has_switched = before.is_some();
            let mut turn = Turn::new(
                Request {
                    words: vec![words.into()],
                    keeps: kept_of_outside(),
                    ..Request::default()
                },
                &setup.limits,
                Remembered::default(),
            );
            if let Some(before) = before.take() {
                turn.go_on_from(before);
            }
            let desk = Desk {
                toolbox: self.toolbox.clone(),
                place: self.place.clone(),
                values: setup.values.clone(),
                limits: setup.limits.clone(),
                channel: self.front.channel(),
                offered: setup.tools.iter().map(|tool| tool.name.clone()).collect(),
                version: self.version.into(),
                request: audit.request.clone(),
                stop: stop.within(),
            };
            let mut groups = (self.groups)(&setup.values, self.place, &session);
            go_on(&mut groups, &earlier);
            groups.iter().for_each(|group| group.heard(words));
            let rules = Rules::of(&Value::Object(setup.values.clone()), self.place)
                .map_err(|error| error.to_string())?;
            let model = (self.models)(&setup, &audit.request)?;
            let switch = |to: &str| {
                let to = if to == "coding" {
                    Mode::Coding
                } else {
                    Mode::Normal
                };
                let hold = |new| *held.lock().unwrap_or_else(PoisonError::into_inner) = new;
                hold(None); // the request's own mark would refuse its switch
                let done = self.modes.switch(to, &|| hold(mark()));
                if held
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner)
                    .is_none()
                {
                    hold(mark());
                }
                done
            };
            let works = Works {
                calls: Calls {
                    setup: &setup,
                    groups: &groups,
                    desk: &desk,
                    rules: &rules,
                    audit: &audit,
                    switch: &switch,
                    has_switched,
                },
                model: &*model,
                hears,
                keeps: Some(&keeps),
                log: log.clone(),
            };
            let start = self.start(&works, &mut turn, &session, words);
            let ended = if stop.is_set() {
                None
            } else {
                Some(works.run(&mut turn, start))
            };
            if let Some(to) = ended
                .as_ref()
                .map(|it| &*it.switched)
                .filter(|to| !to.is_empty())
            {
                let to = if to == "coding" {
                    Mode::Coding
                } else {
                    Mode::Normal
                };
                *now.lock().unwrap_or_else(PoisonError::into_inner) = to;
                before = Some(turn);
                earlier = groups;
                setup = self.setup(to)?;
                continue;
            }
            let text = ending(ended, &mut turn, &works, stop);
            let took = turn.started.elapsed();
            let seconds: f64 = format!("{:.2}", took.as_secs_f64())
                .parse()
                .unwrap_or_default();
            let mut line = json!({"text": text, "seconds": seconds});
            if turn.is_stopped {
                line["stopped"] = true.into();
            }
            if turn.rate > 0.0 {
                line["rate"] = format!("{:.1}", turn.rate)
                    .parse::<f64>()
                    .unwrap_or_default()
                    .into();
            }
            audit.record("reply", line);
            keeps.keep(|it| it.reply_of(&text, took, turn.is_stopped));
            if turn.forgets {
                // Nothing follows it here. What is kept says so all the same.
                keeps.keep(Transcript::cleared);
                audit.record("memory_cleared", json!({}));
            }
            self.modes.used();
            return Ok(Reply {
                text,
                outcome: endings::outcome(&turn),
            });
        }
    }

    /// What the engine is given of it.
    fn start(&self, works: &Works<'_>, turn: &mut Turn, session: &str, words: &str) -> Value {
        let setup = works.calls.setup;
        let today = jiff::ZonedDateTime::now().date();
        let instructions =
            setup.instructions(self.place, today, "") + &setup.earlier(self.place, session);
        let persona = Path::new(&self.place.state).join("persona.json");
        let language = notes::language(&persona);
        let mut parts = vec![json!({"text": words, "origin": "user"})];
        let found = recalled(works, turn, words, &language);
        if !found.is_empty() {
            parts.push(json!({"text": found, "origin": "own"}));
        }
        let budget = for_memory(&setup.limits, &instructions, &setup.tools, 1.0);
        let before = Before {
            budget,
            ratio: 1.0,
            ..Before::default()
        };
        let asked = Asked {
            request: &works.calls.audit.request,
            session: (!session.is_empty()).then_some(session),
            parts,
            pictures: Vec::new(),
            instructions,
            language: &language,
            is_heard: false,
            seconds: turn.left(),
        };
        setup.start(&before, asked)
    }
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
    let text = found["text"]
        .as_str()
        .unwrap_or_default()
        .trim_matches('\n')
        .to_owned();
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
        request.outside.insert(FROM_BEFORE.into());
        request
            .first_outside
            .get_or_insert_with(|| FROM_BEFORE.into());
    }
    audit.record("memory_recall", line);
    text
}

/// The words that a request ends with (`_ended` and `_lost` of `engineagent.py`).
fn ending(
    ended: Option<crate::run::Ended>,
    turn: &mut Turn,
    works: &Works<'_>,
    stop: &Stop,
) -> String {
    let stopped = |turn: &mut Turn| {
        turn.is_stopped = true;
        if works.hears.drafts() {
            endings::stopped(turn)
        } else {
            String::new()
        }
    };
    let Some(ended) = ended else {
        return stopped(turn);
    };
    let audit = works.calls.audit;
    let Some(finish) = ended.finish else {
        log::Event::new(
            log::Level::Error,
            "engine.lost",
            "The engine ended without an answer, or did not stop",
        )
        .write();
        audit.record("engine_lost", json!({"started": true}));
        return match () {
            () if stop.is_set() => stopped(turn),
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
        return match &ended.again {
            Some(args) => repeated(args, reply),
            None => reply.into(),
        };
    }
    if stop.is_set() {
        return stopped(turn);
    }
    if ended.is_late {
        return endings::out_of_time(turn);
    }
    match &ended.failure {
        Some(why) => endings::failed(turn, why, &works.calls.setup.limits, audit),
        None => endings::without_answer(turn, text("code"), audit),
    }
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
