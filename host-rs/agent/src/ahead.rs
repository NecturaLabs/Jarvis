//! Has the model read what the user's next request begins with while they still say it (`prime`,
//! `prime_if_changed` and `prime_conversation` of `jarvis/agent`). The server keeps what it read last, so
//! the request then costs it only its own words.
//!
//! The question is the one that the request will ask, but for the user's words: its instructions, its tools
//! and the conversation. One token is asked for and dropped. Nothing runs and nothing is kept.

use std::{
    path::Path,
    sync::{Arc, OnceLock},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

use jarvis_operations::Front;
use jarvis_program::log;
use jarvis_services::{Mode, mode};
use jarvis_system::scope::Stop;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{
    model::Patience, notes, request::Jarvis, room::fixed, run, setup::Setup, start::Asked,
    talk::Talk,
};

const LOOK: Duration = Duration::from_millis(10);
/// The longest that the model may read.
const READS: Patience = Patience {
    answer: Duration::from_secs(60),
    load: Duration::ZERO,
};

/// What is read.
#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum What {
    /// The instructions and the tools.
    Prompt,
    /// The same, if they are others than the model read last.
    IfChanged,
    /// All that the next request begins with, when the model read anything else since.
    Conversation,
}

/// Told whether the model read it. None: there was nothing to do.
pub type Tells = Box<dyn FnOnce(Option<bool>) + Send>;

/// What the model read last, as far as a conversation knows.
#[derive(Default)]
pub(crate) struct Ahead {
    /// The instructions of the last request or reading, and the mode that they are of.
    pub known: Option<(String, Mode)>,
    /// The question whose beginning the model read last of all.
    read: Option<Value>,
    reading: Option<Reading>,
}

struct Reading {
    /// Whether the model read it, once it is over: before anyone is told.
    is_read: Arc<OnceLock<bool>>,
    thread: JoinHandle<()>,
}

impl Reading {
    fn is_over(&self) -> bool {
        self.is_read.get().is_some() || self.thread.is_finished()
    }
}

impl Ahead {
    /// Whether the model still reads. One that did not get to it read nothing.
    fn is_reading(&mut self) -> bool {
        if let Some(done) = self.reading.take_if(|reading| reading.is_over())
            && done.is_read.get() != Some(&true)
        {
            self.read = None;
        }
        self.reading.is_some()
    }

    /// The model reads something else now, so what comes next is read ahead anew.
    pub fn forget(&mut self) {
        self.read = None;
    }

    /// Waits for a reading before the model is asked for something else, unless the request is stopped or
    /// has no time left.
    pub fn is_over(&mut self, stop: &Stop, left: Duration) {
        let since = Instant::now();
        while self.is_reading() && !stop.is_set() && since.elapsed() < left {
            thread::sleep(LOOK);
        }
        self.read = None;
    }
}

impl Jarvis<'_> {
    /// Has the model read ahead on a thread of its own, so that a request may begin meanwhile.
    pub fn reads_ahead(&self, talk: &mut Talk, what: What, stop: &Stop, tells: Tells) {
        let Some(setup) = self.follow(talk).ok().filter(|_| !talk.ahead.is_reading()) else {
            tells(None);
            return;
        };
        let audit = self.audit(String::new(), None);
        talk.follow_style(&setup, Path::new(&self.place.state), &audit);
        if what == What::Conversation {
            self.fresh(talk, false, &audit);
        }
        self.lists_earlier(talk, &setup);
        let now = (self.instructions(talk, &setup), setup.mode);
        if what == What::IfChanged && talk.ahead.known.as_ref() == Some(&now) {
            tells(None);
            return;
        }
        let question = self.question(talk, &setup, &now.0, what == What::Conversation);
        let is_read = question.is_some() && question == talk.ahead.read;
        if what == What::Conversation && is_read {
            tells(None);
            return;
        }
        talk.ahead.known = Some(now);
        let messages = talk.conversation.fitted().messages().len();
        let model = (self.models)(&setup, "");
        let (Some(question), Ok(model)) = (question, model) else {
            tells(Some(false));
            return;
        };
        talk.ahead.read = (what == What::Conversation).then(|| question.clone());
        let (place, stop) = (self.place.clone(), stop.clone());
        let is_read = Arc::new(OnceLock::new());
        let ends = is_read.clone();
        let thread = thread::spawn(move || {
            let began = Instant::now();
            // No change of the mode ends the model below it.
            let held = mode::answering(&place, &|| stop.is_set());
            let done = model.ask(&question, READS, &stop, None);
            drop(held);
            if let Err(why) = &done {
                let line = "The model did not read the start of the next request";
                log::Event::new(log::Level::Warning, "agent.ahead.unread", line)
                    .error(format_args!("{:?}", why.kind))
                    .write();
            } else {
                let seconds = run::hundredths(began.elapsed().as_secs_f64());
                let (event, line) = match what {
                    What::Conversation => (
                        "conversation_primed",
                        json!({"seconds": seconds, "messages": messages}),
                    ),
                    _ => ("prompt_primed", json!({"seconds": seconds})),
                };
                audit.record(event, line);
            }
            let _ = ends.set(done.is_ok());
            tells(Some(done.is_ok()));
        });
        talk.ahead.reading = Some(Reading { is_read, thread });
    }

    /// What the next request will ask first, without the user's words. None: something else comes first,
    /// such as a summary.
    fn question(
        &self,
        talk: &mut Talk,
        setup: &Setup,
        instructions: &str,
        with_conversation: bool,
    ) -> Option<Value> {
        talk.fixed = fixed(instructions, &setup.tools);
        talk.makes_room(&setup.limits);
        let mut seen = talk.conversation.fitted();
        if !with_conversation {
            seen.clear();
        }
        let groups = if seen.is_empty() {
            Vec::new()
        } else {
            talk.goes_on_with(setup, false)
        };
        let persona = Path::new(&self.place.state).join("persona.json");
        let asked = Asked {
            request: "ahead",
            session: None,
            parts: Vec::new(),
            pictures: Vec::new(),
            instructions: instructions.into(),
            language: &notes::language(&persona),
            is_heard: setup.front == Front::Voice,
            seconds: setup.limits.max_seconds,
            thinking: setup.limits.thinking.as_ref(),
        };
        let mut start = setup.start(&talk.before(&seen, groups), asked);
        start["prime"] = true.into();
        run::first_question(setup, start)
    }
}
