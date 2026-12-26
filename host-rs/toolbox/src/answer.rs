//! Which crate does a call, and how its end is told.

use std::{sync::Arc, time::Duration};

use jarvis_filter::{Filters, Verdict};
use jarvis_schedule::tools;
use jarvis_system::scope::Stop;
use jarvis_tools_media::{Download, Failed, Watch};
use jarvis_tools_pc::commands::Commands;
use jarvis_tools_spotify::{Spotify, Step};
use jiff::tz::TimeZone;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{Call, Caller, Held, Session, documents, lookups, memory, switching};

impl Held {
    /// Answers one call, as the crate says. `asks` is asked back meanwhile.
    pub async fn answer(
        &self,
        call: Call,
        session: &Session,
        stop: Stop,
        asks: Arc<dyn Caller>,
    ) -> Value {
        let _turn = tokio::select! {
            turn = self.turns.acquire() => match turn {
                Ok(turn) => Some(turn),
                Err(_) => return Value::Null,
            },
            // It says itself that it changed nothing, and that needs no turn.
            () = stopped(&stop), if jarvis_tools_memory::knows(&call.name) => None,
        };
        if lookups::knows(&call.name) {
            return lookups::call(&self.web, session, call, &stop, asks).await;
        }
        if Spotify::knows(&call.name) {
            let Ok(Operation { step, args }) = Operation::deserialize(call.args) else {
                return Value::Null;
            };
            let (session, setting) = (&session.spotify, &call.setting);
            let answered = self
                .spotify
                .call(session, &call.name, step, &args, setting, &*asks);
            return answered.await.unwrap_or(Value::Null);
        }
        if jarvis_tools_pc::knows(&call.name) {
            let Call {
                request,
                name,
                args,
                setting,
                ..
            } = call;
            let itself = self.program.clone();
            let work = move || {
                let work = || jarvis_tools_pc::call(&name, args, setting, &itself, &stop);
                jarvis_program::request::within_here(&request, work)
            };
            // An empty one: it failed inside, and what it did until then is not known.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if tools::knows(&call.name) {
            let work = move || {
                let zone = TimeZone::system();
                tools::call(&call.name, call.args, call.setting, &zone)
            };
            // An empty one: it failed inside, and what it did until then is not known.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if jarvis_tools_memory::knows(&call.name) {
            let work =
                move || jarvis_tools_memory::call(&call.name, call.args, call.setting, &stop);
            // An empty one: it failed inside, and whether it changed something is not known.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if jarvis_tools_desktop::knows(&call.name) {
            let work = move || {
                let is_stopped = || stop.is_set();
                jarvis_tools_desktop::call(&call.name, call.args, call.setting, &is_stopped)
            };
            // An empty one: it failed inside, and what it did until then is not known.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if jarvis_tools_processes::knows(&call.name) {
            let pc = self.pc.clone();
            let work = move || {
                let Call {
                    name,
                    args,
                    setting,
                    ..
                } = call;
                jarvis_tools_processes::call(&name, args, setting, &pc, &stop)
            };
            // An empty one: it failed inside, and whether it stopped a process is not known.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if jarvis_tools_guides::knows(&call.name) {
            let work = move || jarvis_tools_guides::call(&call.name, call.args, call.setting);
            // An empty one: it failed inside, and the caller says that nothing could be read.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if jarvis_tools_about::knows(&call.name) {
            let work = move || jarvis_tools_about::call(&call.name, call.args, call.setting);
            // An empty one: it failed inside, and the caller says that nothing could be read.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if jarvis_tools_artifacts::knows(&call.name) {
            let Call {
                name,
                args,
                setting,
                ..
            } = call;
            let work = move || jarvis_tools_artifacts::call(&name, args, setting, &stop);
            // An empty one: it failed inside, and what it did until then is not known.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if switching::knows(&call.name) {
            let work = move || {
                let Call {
                    request,
                    name,
                    args,
                    setting,
                    ..
                } = call;
                let work = || switching::call(&name, args, setting, &request, &stop, &*asks);
                jarvis_program::request::within_here(&request, work)
            };
            // An empty one: it failed inside, and how far the switch came is not known.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        if documents::knows(&call.name) {
            let work = move || documents::call(&call.name, &call.args, call.setting, &stop);
            // An empty one: it failed inside, and whether a file was made is not known.
            let done = tokio::task::spawn_blocking(work).await;
            return done.unwrap_or_else(|_| json!({}));
        }
        if Commands::knows(&call.name) {
            let done = self
                .commands
                .call(&call.name, call.args, call.setting, stop);
            return done.await.unwrap_or(Value::Null);
        }
        if jarvis_reports::knows(&call.name) {
            let work = move || jarvis_reports::call(&call.name, call.args);
            // An empty one: it failed inside. No file was written.
            let done = tokio::task::spawn_blocking(work).await;
            return done.map_or_else(|_| json!({}), |done| done.unwrap_or(Value::Null));
        }
        match &*call.name {
            "calculate" => {
                let Ok(asked) = Calculated::deserialize(call.args) else {
                    return Value::Null;
                };
                let done = tokio::task::spawn_blocking(move || asked.answer()).await;
                return done.unwrap_or_else(|_| json!({}));
            }
            memory::NAME => {
                let Ok(asked) = memory::Asked::deserialize(call.args) else {
                    return Value::Null;
                };
                // An empty one: it failed inside, and whether it changed something is not known.
                let done = tokio::task::spawn_blocking(move || memory::call(&asked)).await;
                return done.unwrap_or_else(|_| json!({}));
            }
            "filter_question" => {
                let Ok(asked) = Judged::deserialize(call.args) else {
                    return Value::Null;
                };
                if let Some(built) = &asked.built {
                    let filters = Filters::of_work(&asked.off);
                    let again = asked.again.as_deref();
                    let question = filters.map(|it| it.built(&built.told(), &asked.user, again));
                    return question
                        .flatten()
                        .unwrap_or_else(|| json!({"too_long": true}));
                }
                let requests: Vec<_> = asked.requests.iter().map(Leaving::told).collect();
                let filters = Filters::without(&asked.off);
                let question = match &asked.again {
                    Some(refused) => filters.second(&requests, &asked.user, refused),
                    None => filters.question(&requests, &asked.user),
                };
                // More than can be judged at once: nothing may leave, and the caller says so.
                return question.unwrap_or_else(|| json!({"too_long": !requests.is_empty()}));
            }
            "filter_verdict" => {
                let Ok(said) = Answered::deserialize(call.args) else {
                    return Value::Null;
                };
                let filters = match said.built {
                    true => Filters::of_work(&said.off),
                    false => Some(Filters::without(&said.off)),
                };
                let verdict = filters.map_or(Verdict::Unjudged, |it| it.verdict(&said.message));
                return match verdict {
                    Verdict::Allowed => json!({"allowed": true}),
                    Verdict::Refused { filter, says } => {
                        json!({"allowed": false, "filter": filter, "says": says})
                    }
                    Verdict::Unjudged => json!({"allowed": null}),
                };
            }
            "media_download" => {
                let Ok(what) = Download::deserialize(call.args) else {
                    return Value::Null;
                };
                let done = self.media.download(&what, &*asks, stop).await;
                return media_answer(done.map(|line| json!({"line": line})));
            }
            "watch_video" => {
                let Ok(what) = Watch::deserialize(call.args) else {
                    return Value::Null;
                };
                let seen = self.media.watch(&what, &*asks, stop).await;
                return media_answer(seen.map(|seen| json!({"seen": seen})));
            }
            _ => {}
        }
        let answered = self
            .web
            .call(&session.web, &call.name, call.args, &call.setting, &*asks);
        answered.await.unwrap_or(Value::Null)
    }
}

/// Waits until `stop` is set.
async fn stopped(stop: &Stop) {
    while !stop.is_set() {
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

/// An empty one lets Python find out for itself, and say in its own way, what fails on this computer.
fn media_answer(answer: Result<Value, Failed>) -> Value {
    answer.unwrap_or_else(|failed| match failed {
        Failed::Said(text) => json!({"failed": {"kind": "operation", "text": text}}),
        Failed::Stopped(text) => json!({"failed": {"kind": "stopped", "text": text}}),
        Failed::Inside(_) => json!({}),
    })
}

/// A sum, which the calculator of the terminal client works out.
#[derive(Deserialize)]
struct Calculated {
    expression: String,
}

impl Calculated {
    fn answer(&self) -> Value {
        match jarvis_local::work_out(&self.expression) {
            Ok(answer) => json!({"answer": answer}),
            Err(no) => json!({"why": no.why, "unreadable": no.unreadable}),
        }
    }
}

/// What is about to leave for the web or what was built, the user's newest words, and the filters that are off.
#[derive(Deserialize)]
struct Judged {
    #[serde(default)]
    requests: Vec<Leaving>,
    built: Option<Built>,
    user: String,
    off: Vec<String>,
    /// The filter that refused them at the first look.
    again: Option<String>,
}

#[derive(Deserialize)]
struct Built {
    files: Vec<String>,
    written: String,
    runs: Vec<String>,
}

impl Built {
    fn told(&self) -> jarvis_filter::Built<'_> {
        jarvis_filter::Built {
            files: &self.files,
            written: &self.written,
            runs: &self.runs,
        }
    }
}

#[derive(Deserialize)]
struct Leaving {
    about_to: String,
    sends: String,
}

impl Leaving {
    fn told(&self) -> jarvis_filter::Request<'_> {
        jarvis_filter::Request {
            about_to: &self.about_to,
            sends: &self.sends,
        }
    }
}

/// What the model answered to a `filter_question`, asked with the same filters off.
#[derive(Deserialize)]
struct Answered {
    message: Value,
    off: Vec<String>,
    /// It was a question about what was built.
    #[serde(default)]
    built: bool,
}

/// The arguments of a call that has two steps.
#[derive(Deserialize)]
struct Operation {
    step: Step,
    args: serde_json::Map<String, Value>,
}
