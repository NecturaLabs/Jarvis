//! What the process logs for the other side's log files (ADR 0074): names, numbers and how each
//! step ended, and nobody's words.
use crate::host::Refused;
use jarvis_engine::{ModelError, agent::display_outcome};
use jarvis_log::{Event, Level, Outcome, set_level};
use serde_json::Value;
use std::{
    sync::{Mutex, MutexGuard},
    time::{Duration, Instant},
};

/// The request in progress. The process has one at a time.
#[derive(Default)]
struct Request {
    /// What the other side calls it in its own log.
    id: Option<String>,
    began: Option<Instant>,
    model_calls: u64,
    tool_calls: u64,
    /// How long the user took to answer about the tool under way.
    asked: Duration,
}

#[derive(Default)]
pub struct Log(Mutex<Request>);

pub fn started(level: &str) {
    set_level(level);
    // A process may serve a single request, so this is no news.
    Event::new(Level::Debug, "program.started", "The program started")
        .code("version", env!("CARGO_PKG_VERSION"))
        .write();
}

impl Log {
    fn now(&self) -> MutexGuard<'_, Request> {
        self.0.lock().unwrap_or_else(|error| error.into_inner())
    }
    fn line(&self, level: Level, name: &'static str, message: &'static str) -> Event {
        let event = Event::new(level, name, message);
        match &self.now().id {
            Some(id) => event.request(id),
            None => event,
        }
    }

    pub fn begin(&self, id: Option<&str>) {
        *self.now() = Request {
            id: id.map(str::to_owned),
            began: Some(Instant::now()),
            ..Request::default()
        };
    }

    /// How a request ended, from its `finish`.
    pub fn end(&self, finish: &Value) {
        let code = finish["code"].as_str().unwrap_or_default();
        let (level, outcome) = match (finish["outcome"].as_str(), code) {
            (Some("completed"), _) => (Level::Info, Outcome::Ok),
            (Some("stopped"), _) => (Level::Info, Outcome::Stopped),
            (_, "ended") => (Level::Info, Outcome::Cut),
            (_, "revoked") => (Level::Info, Outcome::Refused),
            (_, "no_answer" | "timed_out") => (Level::Warning, Outcome::Timeout),
            _ => (Level::Warning, Outcome::Failed),
        };
        let mut event = self
            .line(level, "engine.request.ended", "The engine ended a request")
            .outcome(outcome);
        if finish["outcome"] == "failed" {
            event = event.error(if code.is_empty() { "other" } else { code });
        }
        if let Some(turns) = finish["forgotten"]["turns"].as_array() {
            event = event.count("forgotten", turns.len() as u64);
        }
        let request = std::mem::take(&mut *self.now());
        event
            .took(since(request.began))
            .count("model_calls", request.model_calls)
            .count("tool_calls", request.tool_calls)
            .write();
    }

    /// `first` is when the reply began to come.
    pub fn model(
        &self,
        began: Instant,
        first: Option<Instant>,
        cut_off: Option<Outcome>,
        answer: &Result<Value, ModelError>,
    ) {
        self.now().model_calls += 1;
        let refused = answer.as_ref().err().map(|error| {
            let refused = error.error.downcast_ref::<Refused>();
            refused.map_or("", |refused| refused.code.as_str())
        });
        let (level, outcome) = match (refused, cut_off) {
            (None, _) => (Level::Info, Outcome::Ok),
            (_, Some(outcome)) => (Level::Info, outcome),
            (Some("no_answer"), _) => (Level::Warning, Outcome::Timeout),
            _ => (Level::Warning, Outcome::Failed),
        };
        let mut event = self
            .line(level, "model.call.ended", "A model call ended")
            .outcome(outcome)
            .took(began.elapsed());
        if let Some(first) = first {
            event = event.count("first_ms", ms(first.duration_since(began)));
        }
        if let Some(code) = refused.filter(|_| cut_off.is_none()) {
            event = event.error(if code.is_empty() { "other" } else { code });
        }
        if let Ok(answer) = answer {
            let usage = &answer["usage"];
            for (name, value) in [
                ("prompt_tokens", &usage["prompt_tokens"]),
                (
                    "cached_tokens",
                    &usage["prompt_tokens_details"]["cached_tokens"],
                ),
                ("completion_tokens", &usage["completion_tokens"]),
            ] {
                if let Some(value) = value.as_u64() {
                    event = event.count(name, value);
                }
            }
        }
        event.write();
    }

    /// The engine applied a rule of its own, such as leaving out a line about the work.
    pub fn step(&self, what: &str) {
        self.line(Level::Info, "agent.noted", "The agent noted a step")
            .code("what", what)
            .write();
    }

    /// The user took so long to say yes or no.
    pub fn asked(&self, time: Duration) {
        self.now().asked += time;
    }

    /// How a tool call ended, or why it was refused, from the receipt that each call leaves.
    pub fn tool(&self, name: &str, receipt: &Value, cut_off: Option<Outcome>) {
        let asked = {
            let mut now = self.now();
            now.tool_calls += 1;
            std::mem::take(&mut now.asked)
        };
        let code = |name: &str| receipt[name].as_str().unwrap_or_default();
        let outcome = match (display_outcome(receipt), cut_off) {
            ("ok", _) => Outcome::Ok,
            ("cancelled" | "uncertain", Some(outcome)) => outcome,
            // Nobody said no: the question ended with the request.
            ("blocked", Some(outcome)) if code("reason") == "denied" => outcome,
            ("cancelled", None) => Outcome::Stopped,
            ("blocked", _) => Outcome::Refused,
            _ => Outcome::Failed,
        };
        let mut event = if outcome == Outcome::Refused {
            let words = "A tool call was refused";
            self.line(Level::Info, "tool.call.refused", words)
        } else {
            self.line(Level::Info, "tool.call.ended", "A tool call ended")
        }
        .code("tool", name)
        .outcome(outcome);
        if outcome != Outcome::Ok {
            event = event.code("reason", code("reason"));
        }
        if let Some(took) = receipt["elapsed_ms"].as_u64() {
            event = event.count("duration_ms", took.saturating_sub(ms(asked)));
        }
        if ms(asked) > 0 {
            event = event.count("asked_ms", ms(asked));
        }
        event.write();
    }
}

fn since(began: Option<Instant>) -> Duration {
    began.map_or(Duration::ZERO, |began| began.elapsed())
}
fn ms(time: Duration) -> u64 {
    u64::try_from(time.as_millis()).unwrap_or(u64::MAX)
}
