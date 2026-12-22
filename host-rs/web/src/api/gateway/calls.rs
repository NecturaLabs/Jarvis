//! Model calls of a computer. They wait in the one line for model turns, which the Python server
//! keeps, one call an account at a time. What is said in them is passed on and kept nowhere; the
//! account is charged for what the model server says a call cost.

use std::{
    collections::BTreeMap,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use bytes::{Buf as _, Bytes, BytesMut};
use http::{Method, StatusCode};
use jarvis_program::{
    log::{Event, Level, Outcome},
    pyjson,
};
use serde_json::{Value, json, value::RawValue};
use tokio::{
    sync::{mpsc, oneshot},
    task::spawn_blocking,
    time::timeout,
};

use super::{
    NO_CALL, TEXTS, failure,
    model::{Model, Reply, Trouble},
};
use crate::{
    api::{Answer, Api, Content, Halt, Said},
    door::Wanted,
    link::Question,
    store::{
        clock,
        devices::Holder,
        usage::{Spent, blocking, limit_words, warning},
    },
    told,
};

pub const BUSY_RETRY: &str = "2";
/// How long a computer may take nothing of its answer.
const STALL: Duration = Duration::from_secs(30);
/// A guess, for a call that ended before the model server said what it cost.
const LETTERS_A_TOKEN: usize = 4;
/// What a computer is told the model is called.
const MODEL: &str = "\"jarvis\"";
const LONGEST_EFFORT: usize = 64;
/// Whose answers a computer may see as they are: a request the model server refused, such as a
/// prompt that is too long, and a model that still loads.
const PASSED_ON: [u16; 3] = [400, 413, 503];

/// Whose call it is, and its ID in the log.
pub struct Caller {
    pub computer: Holder,
    pub request: String,
}

/// A line of a streamed answer.
pub enum Line {
    /// An event of the model, as JSON on one line that does not name the model.
    Event(String),
    Other(String),
}

/// Where an answer goes: an HTTP reply, or a turn on a computer's socket.
pub trait Exchange: Send {
    /// Ends when nobody waits for the answer any more.
    fn gone(&mut self) -> impl Future<Output = ()> + Send;
    /// The whole answer, or why there is none.
    fn whole(&mut self, said: Said) -> impl Future<Output = ()> + Send;
    /// A streamed answer begins, with these headers.
    fn begin(&mut self, extra: Vec<(&'static str, String)>);
    fn line(&mut self, line: Line);
    /// Sends the lines so far. False when nobody takes them.
    fn flush(&mut self) -> impl Future<Output = bool> + Send;
    /// The streamed answer is over; something is missing when it is not `whole`.
    fn end(&mut self, whole: bool) -> impl Future<Output = ()> + Send;
}

/// A call as it goes to the model server, but for the model and its effort.
pub struct Call {
    /// A JSON object without its end.
    sent: String,
    effort: Option<String>,
    streams: bool,
    body: Bytes,
}

type Fields<'a> = BTreeMap<String, &'a RawValue>;

fn read<T: serde::de::DeserializeOwned>(raw: Option<&&RawValue>) -> Option<T> {
    serde_json::from_str(raw?.get()).ok()
}

/// Whether it is a list with something in it.
fn is_filled(raw: Option<&&RawValue>) -> bool {
    let list = raw.and_then(|raw| raw.get().strip_prefix('['));
    list.is_some_and(|list| !list.trim_ascii_start().starts_with(']'))
}

impl Call {
    /// The call without what a computer may not choose: a pinned prefix, several answers, a reply
    /// longer than `most` tokens. `None` when it is no chat completion.
    pub fn read(body: Bytes, most: i64) -> serde_json::Result<Option<Self>> {
        let mut fields: Fields<'_> = serde_json::from_slice(&body)?;
        if !is_filled(fields.get("messages")) {
            return Ok(None);
        }
        for dropped in ["strata_prefix", "n", "model", "stream_options"] {
            fields.remove(dropped);
        }
        let effort: Option<String> = read(fields.get("reasoning_effort"));
        if effort.is_some() {
            fields.remove("reasoning_effort");
        }
        let streams = read(fields.get("stream")) == Some(true);
        let mut sent = String::with_capacity(body.len() + 256);
        sent.push('{');
        for name in ["max_tokens", "max_completion_tokens"] {
            let asked = fields.remove(name);
            let few = read::<Value>(asked.as_ref()).and_then(|asked| asked.as_i64());
            let few = few.filter(|asked| (1..most).contains(asked));
            if few.is_some() || name == "max_tokens" || asked.is_some() {
                put(&mut sent, name, &few.unwrap_or(most).to_string());
            }
        }
        if streams {
            put(&mut sent, "stream_options", r#"{"include_usage":true}"#);
        }
        for (name, value) in fields {
            put(&mut sent, &name, value.get());
        }
        Ok(Some(Self {
            sent,
            effort,
            streams,
            body,
        }))
    }

    /// Whether the effort is no word the Python server would know.
    fn effort_is_odd(&self) -> bool {
        let effort = self.effort.as_deref().unwrap_or_default();
        effort.len() > LONGEST_EFFORT
    }

    /// The call for the model `name`, with the effort by its own word.
    fn to(&self, name: &str, effort: Option<&str>) -> Bytes {
        let mut sent = self.sent.clone();
        put(&mut sent, "model", &json!(name).to_string());
        if let Some(effort) = effort {
            put(&mut sent, "reasoning_effort", &json!(effort).to_string());
        }
        sent.push('}');
        sent.into()
    }

    /// What it cost when nobody said: by the size of its messages, and the pieces of the reply.
    fn guess(&self, pieces: i64) -> Spent {
        let fields: Option<Fields<'_>> = serde_json::from_slice(&self.body).ok();
        let messages = fields.as_ref().and_then(|fields| fields.get("messages"));
        let size = messages.map_or(0, |raw| {
            let read: Option<Value> = serde_json::from_str(raw.get()).ok();
            read.map_or(raw.get().len(), |read| pyjson::dumps(&read).len())
        });
        Spent {
            prompt: i64::try_from(size.div_ceil(LETTERS_A_TOKEN)).unwrap_or(i64::MAX),
            completion: pieces,
            cached: 0,
        }
    }
}

/// Adds a field to a JSON object that has no end yet.
fn put(object: &mut String, name: &str, value: &str) {
    if object.len() > 1 {
        object.push(',');
    }
    object.push_str(&json!(name).to_string());
    object.push(':');
    object.push_str(value);
}

/// An event or answer of the model server without the model's real name, as JSON on one line.
fn unnamed(fields: &Fields<'_>) -> String {
    let mut out = String::from("{");
    for (name, value) in fields {
        let value = value.get();
        put(&mut out, name, if name == "model" { MODEL } else { value });
    }
    out.push('}');
    out
}

/// What the line in the log tells of a call.
struct Told {
    came: Instant,
    waited: Option<Duration>,
    outcome: Outcome,
    spent: Option<Spent>,
}

impl Told {
    fn write(&self, caller: &Caller) {
        let tokens = |count: i64| u64::try_from(count).unwrap_or_default();
        let line = "A computer's model call ended";
        let mut line = Event::new(Level::Info, "gateway.call.ended", line)
            .request(&caller.request)
            .code("account", &caller.computer.profile)
            .outcome(self.outcome)
            .took(self.came.elapsed());
        if let Some(waited) = self.waited {
            let waited = u64::try_from(waited.as_millis()).unwrap_or(u64::MAX);
            line = line.count("waited_ms", waited);
        }
        if let Some(spent) = &self.spent {
            line = line
                .count("prompt_tokens", tokens(spent.prompt))
                .count("cached_tokens", tokens(spent.cached))
                .count("completion_tokens", tokens(spent.completion));
        }
        line.write();
    }
}

/// How the model's answer to a call ended.
enum Ended {
    /// The computer left before anything was sent to the model server.
    Left,
    /// It was given as a whole, or refused.
    Told(Said, Option<Spent>),
    /// It was streamed, as far as `whole` says.
    Streamed {
        whole: bool,
        gone: bool,
        spent: Spent,
    },
}

impl Api {
    /// Answers a call over HTTP. When this is dropped, the computer is gone.
    pub(in crate::api) async fn call(
        self: &Arc<Self>,
        wanted: &Wanted,
        body: Bytes,
        request: &str,
    ) -> (Answer, String) {
        let Some(call) = &wanted.call else {
            return (Err(Halt::HandOn), String::new());
        };
        let (api, bearer) = (Arc::clone(self), call.bearer.clone());
        let named = request.to_owned();
        let admitted = spawn_blocking(move || api.admit(&bearer, &named)).await;
        let (caller, warned) = match admitted {
            Ok(Ok(Ok(admitted))) => admitted,
            Ok(Ok(Err((said, account)))) => return (Ok(said), account),
            _ => return (Err(Halt::HandOn), String::new()),
        };
        let account = caller.computer.profile.clone();
        let call = match Call::read(body, self.usage.limits.reply_tokens) {
            // What this program cannot read may still be JSON to Python.
            Err(_) => return (Err(Halt::HandOn), account),
            Ok(None) => return (Ok(no_call(&caller)), account),
            Ok(Some(call)) if self.model.is_none() || call.effort_is_odd() => {
                return (Err(Halt::HandOn), account);
            }
            Ok(Some(call)) => call,
        };
        let (first, said) = oneshot::channel();
        let (pieces, taken) = mpsc::channel(8);
        let mut out = Http {
            first: Some(first),
            taken: Some(taken),
            pieces,
            held: BytesMut::new(),
        };
        let api = Arc::clone(self);
        // On its own, so that what it cost is counted when the computer leaves.
        tokio::spawn(async move { api.complete(&caller, &call, warned, &mut out).await });
        let said = said.await;
        let answer = said.map_err(|_| Halt::Broken(anyhow::anyhow!("the call has no answer")));
        (answer, account)
    }

    /// Lets a computer's call in, or says why not, with the account. An answer near a limit has a warning.
    #[expect(clippy::type_complexity)]
    pub(super) fn admit(
        &self,
        bearer: &str,
        request: &str,
    ) -> anyhow::Result<Result<(Caller, Option<String>), (Said, String)>> {
        let computer = match self.known(bearer, request)? {
            Ok(computer) => computer,
            Err(refused) => return Ok(Err(refused)),
        };
        let profile = &computer.profile;
        let used = self.usage.of(profile, || self.access.is_owner(profile))?;
        if let Some((window, resets)) = blocking(&used) {
            let now = clock();
            let words = limit_words(window, resets - now);
            told::refused(request, Some(profile), "gateway-call", "usage_limit");
            let mut said = Said::json(
                StatusCode::TOO_MANY_REQUESTS,
                &json!({"error": {
                    "message": words, "type": "usage_limit",
                    "window": window, "resets_at": resets,
                }}),
            );
            let wait = (resets - now).ceil().max(1.0);
            said.extra.push(("Retry-After", format!("{wait}")));
            return Ok(Err((said, computer.profile)));
        }
        let warned = warning(&used, self.usage.limits.warn_at);
        let request = request.to_owned();
        Ok(Ok((Caller { computer, request }, warned)))
    }

    /// Has the model answer a call, and counts what that cost.
    pub(super) async fn complete(
        self: &Arc<Self>,
        caller: &Caller,
        call: &Call,
        warned: Option<String>,
        out: &mut impl Exchange,
    ) {
        let mut told = Told {
            came: Instant::now(),
            waited: None,
            outcome: Outcome::Stopped,
            spent: None,
        };
        let question = Question::ModelTurn {
            profile: &caller.computer.profile,
            effort: call.effort.as_deref(),
        };
        let turn = tokio::select! {
            turn = self.link.turn(question) => turn,
            () = out.gone() => return told.write(caller), // nothing was sent on
        };
        let model = self.model.as_ref();
        let (name, effort, turn) = match (turn, model) {
            (Ok((said, turn)), Some(_)) if said["model"].is_string() => {
                let words = |name: &str| said[name].as_str().map(str::to_owned);
                (words("model").unwrap_or_default(), words("effort"), turn)
            }
            (said, _) => {
                let is_running = matches!(&said, Ok((said, _)) if said["why"] == json!("running"));
                told.outcome = Outcome::Refused;
                // One that waited for nothing has only its refusal in the log.
                if !is_running {
                    told.write(caller);
                }
                return out.whole(no_turn(caller, is_running)).await;
            }
        };
        told.waited = Some(told.came.elapsed());
        let Some(model) = model else { return };
        let extra: Vec<_> = warned
            .map(|warned| ("X-Jarvis-Usage-Warning", warned))
            .into_iter()
            .collect();
        let sent = call.to(&name, effort.as_deref());
        let ended = self.forward(model, caller, call, sent, extra, out).await;
        // The computer's next call may come as soon as it has all of this one.
        turn.over().await;
        match ended {
            Ended::Told(said, spent) => {
                told.outcome = match &spent {
                    Some(_) => Outcome::Ok,
                    None => Outcome::Failed,
                };
                told.spent = spent;
                out.whole(said).await;
            }
            Ended::Left => out.end(false).await,
            Ended::Streamed { whole, gone, spent } => {
                if !whole && !gone {
                    failure(&caller.request, &caller.computer.profile, None);
                }
                told.outcome = Outcome::Ok;
                told.spent = Some(spent);
                out.end(whole).await;
            }
        }
        told.write(caller);
    }

    async fn forward(
        self: &Arc<Self>,
        model: &Model,
        caller: &Caller,
        call: &Call,
        sent: Bytes,
        extra: Vec<(&'static str, String)>,
        out: &mut impl Exchange,
    ) -> Ended {
        let begins = AtomicBool::new(false);
        let asked = model.ask(Method::POST, "/chat/completions", sent, &begins);
        let reply = if call.streams {
            tokio::select! {
                reply = asked => reply,
                () = out.gone() => {
                    if !begins.load(Ordering::Relaxed) {
                        return Ended::Left;
                    }
                    let spent = call.guess(0);
                    self.count(caller, spent).await;
                    return Ended::Streamed { whole: false, gone: true, spent };
                }
            }
        } else {
            asked.await // what it costs is known only at its end
        };
        let mut reply = match reply {
            Ok(reply) => reply,
            Err(trouble) => return Ended::Told(no_answer(caller, &trouble), None),
        };
        if reply.is_refusal() {
            let said = refusal(caller, &mut reply).await;
            if reply.status < 500 {
                model.keep(reply);
            }
            return Ended::Told(said, None);
        }
        if call.streams {
            out.begin(extra);
            return self.stream(model, caller, call, reply, out).await;
        }
        let content = match reply.rest().await {
            Ok(content) => content,
            Err(trouble) => return Ended::Told(no_answer(caller, &trouble), None),
        };
        let status = reply.status;
        model.keep(reply);
        let fields: Option<Fields<'_>> = serde_json::from_slice(&content).ok();
        let usage = fields.as_ref().and_then(|fields| fields.get("usage"));
        let usage = read::<Value>(usage).filter(|usage| !usage.is_null());
        let spent = usage.map_or_else(|| call.guess(0), |usage| Spent::read(&usage));
        self.count(caller, spent).await;
        let body = match &fields {
            Some(fields) => unnamed(fields).into(),
            None => Bytes::from(content.clone()),
        };
        let mut said = whole(status, body);
        said.extra = extra;
        Ended::Told(said, Some(spent))
    }

    /// Passes the lines of a streamed answer on as they come. Leaving it ends the model's reply.
    async fn stream(
        self: &Arc<Self>,
        model: &Model,
        caller: &Caller,
        call: &Call,
        mut reply: Reply,
        out: &mut impl Exchange,
    ) -> Ended {
        let mut spent = None;
        let mut pieces = 0;
        let mut left = BytesMut::new();
        let (whole, gone) = loop {
            let piece = tokio::select! {
                piece = reply.piece() => piece,
                () = out.gone() => break (false, true),
            };
            let is_last = match piece {
                Ok(Some(piece)) => {
                    left.extend_from_slice(&piece);
                    false
                }
                Ok(None) => true,
                Err(_) => break (false, false),
            };
            loop {
                let line = match left.iter().position(|byte| *byte == b'\n') {
                    Some(end) => {
                        let line = left.split_to(end);
                        left.advance(1);
                        line
                    }
                    None if is_last && !left.is_empty() => left.split(),
                    None => break,
                };
                let line = line.strip_suffix(b"\r").unwrap_or(&line);
                let line = String::from_utf8_lossy(line);
                let (cost, is_piece, line) = event(&line);
                pieces += i64::from(is_piece);
                if let (Some(cost), None) = (cost, spent) {
                    // Before the line that says so goes on, so that no call outruns its count.
                    self.count(caller, cost).await;
                    spent = Some(cost);
                }
                out.line(line);
            }
            if !out.flush().await {
                break (false, true);
            }
            if is_last {
                break (true, false);
            }
        };
        if whole {
            model.keep(reply);
        }
        let spent = match spent {
            Some(spent) => spent,
            None => {
                let spent = call.guess(pieces);
                self.count(caller, spent).await;
                spent
            }
        };
        Ended::Streamed { whole, gone, spent }
    }

    /// Charges an account for a call.
    async fn count(self: &Arc<Self>, caller: &Caller, spent: Spent) {
        let (api, computer) = (Arc::clone(self), caller.computer.clone());
        let counted = spawn_blocking(move || {
            let Holder { id, profile } = &computer;
            api.usage.record(profile, spent, id, "cli")
        });
        if !matches!(counted.await, Ok(Ok(()))) {
            Event::new(Level::Error, "web.refused", "A call was not counted")
                .request(&caller.request)
                .code("account", &caller.computer.profile)
                .code("what", "gateway-count")
                .code("reason", "usage-file")
                .outcome(Outcome::Failed)
                .write();
        }
    }
}

/// What a line cost, whether it is a piece of the reply, and the line to pass on.
fn event(line: &str) -> (Option<Spent>, bool, Line) {
    let fields: Option<Fields<'_>> = line
        .strip_prefix("data:")
        .and_then(|data| serde_json::from_str(data).ok());
    let Some(fields) = fields else {
        return (None, false, Line::Other(line.to_owned()));
    };
    let usage = read::<Value>(fields.get("usage")).filter(Value::is_object);
    (
        usage.map(|usage| Spent::read(&usage)),
        is_filled(fields.get("choices")),
        Line::Event(unnamed(&fields)),
    )
}

fn whole(status: u16, body: Bytes) -> Said {
    Said {
        status: StatusCode::from_u16(status).unwrap_or(StatusCode::BAD_GATEWAY),
        kind: "application/json".to_owned(),
        body: body.into(),
        extra: Vec::new(),
        sign_in: None,
    }
}

fn no_call(caller: &Caller) -> Said {
    let account = Some(&caller.computer.profile);
    told::refused(&caller.request, account, "gateway-call", NO_CALL);
    super::no_call()
}

fn refused(caller: &Caller, status: StatusCode, kind: &str, words: &str) -> Said {
    let account = Some(&caller.computer.profile);
    told::refused(&caller.request, account, "gateway-call", kind);
    Said::json(status, &json!({"error": {"message": words, "type": kind}}))
}

/// The call did not begin, so the computer may send it again.
pub fn not_started(mut said: Said) -> Said {
    said.extra = vec![
        ("Retry-After", BUSY_RETRY.to_owned()),
        ("Jarvis-Dispatch", "not-started".to_owned()),
    ];
    said
}

fn no_turn(caller: &Caller, is_running: bool) -> Said {
    let (status, words) = if is_running {
        (StatusCode::CONFLICT, "running")
    } else {
        (StatusCode::SERVICE_UNAVAILABLE, "busy")
    };
    not_started(refused(caller, status, "busy", TEXTS.at(words).words()))
}

fn no_answer(caller: &Caller, trouble: &Trouble) -> Said {
    match trouble {
        Trouble::Unreached => {
            let (status, words) = (StatusCode::SERVICE_UNAVAILABLE, "model_unreached");
            let words = TEXTS.at(words).words();
            not_started(refused(caller, status, "upstream", words))
        }
        Trouble::Lost => {
            let words = TEXTS.at("model_silent").words();
            refused(caller, StatusCode::BAD_GATEWAY, "upstream", words)
        }
    }
}

/// What a computer hears when the model server refused its call.
async fn refusal(caller: &Caller, reply: &mut Reply) -> Said {
    if !PASSED_ON.contains(&reply.status) {
        failure(
            &caller.request,
            &caller.computer.profile,
            Some(reply.status),
        );
        let words = TEXTS.at("model_failed").words();
        return Said::json(
            StatusCode::BAD_GATEWAY,
            &json!({"error": {"message": words, "type": "upstream"}}),
        );
    }
    match reply.rest().await {
        Ok(content) => {
            let mut said = whole(reply.status, content.into());
            let retry = reply.retry_after.take();
            said.extra = retry
                .map(|retry| ("Retry-After", retry))
                .into_iter()
                .collect();
            said
        }
        Err(trouble) => no_answer(caller, &trouble),
    }
}

/// A call's answer as an HTTP reply.
struct Http {
    first: Option<oneshot::Sender<Said>>,
    /// The other end of `pieces`, until the reply begins.
    taken: Option<mpsc::Receiver<Bytes>>,
    pieces: mpsc::Sender<Bytes>,
    held: BytesMut,
}

impl Http {
    async fn send(&self, piece: Bytes) -> bool {
        matches!(timeout(STALL, self.pieces.send(piece)).await, Ok(Ok(())))
    }
}

impl Exchange for Http {
    async fn gone(&mut self) {
        match &mut self.first {
            Some(first) => first.closed().await,
            None => self.pieces.closed().await,
        }
    }

    async fn whole(&mut self, said: Said) {
        if let Some(first) = self.first.take() {
            let _ = first.send(said); // the computer may have left
        }
    }

    fn begin(&mut self, extra: Vec<(&'static str, String)>) {
        if let (Some(first), Some(taken)) = (self.first.take(), self.taken.take()) {
            let mut said = whole(200, Bytes::new());
            "text/event-stream".clone_into(&mut said.kind);
            said.body = Content::Pieces { size: None, taken };
            said.extra = extra;
            let _ = first.send(said);
        }
    }

    fn line(&mut self, line: Line) {
        match line {
            Line::Event(event) => {
                self.held.extend_from_slice(b"data: ");
                self.held.extend_from_slice(event.as_bytes());
            }
            Line::Other(line) => self.held.extend_from_slice(line.as_bytes()),
        }
        self.held.extend_from_slice(b"\n");
    }

    async fn flush(&mut self) -> bool {
        if self.held.is_empty() {
            return !self.pieces.is_closed();
        }
        let piece = self.held.split().freeze();
        self.send(piece).await
    }

    async fn end(&mut self, whole: bool) {
        // Without its last word the reply is cut short.
        if whole {
            self.send(Bytes::new()).await;
        }
    }
}
