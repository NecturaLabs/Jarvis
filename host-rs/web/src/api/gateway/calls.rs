//! Model calls of a computer. They wait in the one line for model turns, which the Python server
//! keeps, one call an account at a time. What is said in them is passed on and kept nowhere; the
//! account is charged for what the model server says a call cost.

use std::{
    collections::BTreeMap,
    ops::Range,
    sync::{
        Arc, OnceLock,
        atomic::{AtomicBool, AtomicI64, Ordering},
    },
    time::{Duration, Instant},
};

use bytes::{Buf as _, Bytes, BytesMut};
use http::{Method, StatusCode};
use jarvis_contracts::{Json, LIMITS};
use jarvis_model::server::{Model, Reply, Trouble};
use jarvis_program::log::{Event, Level, Outcome};
use serde_json::{Value, json, value::RawValue};
use tokio::{
    sync::{mpsc, oneshot},
    task::{block_in_place, spawn_blocking},
    time::{sleep, timeout},
};

use super::{NO_CALL, TEXTS, failure, messages::put_messages, words::request_words};
use crate::{
    api::{
        Answer, Api, Content, Halt, Pieces, Said,
        known::{Known, all, can_be_read, length_in_python, nests_deeper},
    },
    door::Wanted,
    link::Question,
    runs::{Asked, Ticket},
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
/// How often it is asked whether a computer is still signed in.
const LOOKS: Duration = Duration::from_millis(500);
/// A guess, for a call that ended before the model server said what it cost.
const LETTERS_A_TOKEN: usize = 4;
/// What a computer is told the model is called.
const MODEL: &str = "\"jarvis\"";
/// The fields a call may have, by what each must be.
const TYPES: Json = LIMITS.at("model_call").at("fields");
const MESSAGES: [&str; 1] = TYPES.at("messages").list();
const YES_NO: [&str; 2] = TYPES.at("yes_no").list();
const INTEGERS: [&str; 5] = TYPES.at("integer").list();
const NUMBERS: [&str; 5] = TYPES.at("number").list();
const WORDS: [&str; 1] = TYPES.at("word").list();
const SOME_WORDS: [&str; 1] = TYPES.at("words").list();
const CHOICES: [&str; 1] = TYPES.at("choice").list();
const OBJECTS: [&str; 1] = TYPES.at("object").list();
const LISTS_OF_OBJECTS: [&str; 1] = TYPES.at("objects").list();
const TEMPLATE_FIELDS: [&str; 1] = LIMITS.at("model_call").at("template_fields").list();
const DEEPEST: usize = LIMITS.at("model_call").at("nesting").whole();
const LONGEST_EFFORT: usize = 64;
/// Whose answers a computer may see as they are: a request the model server refused, such as a
/// prompt that is too long, and a model that still loads.
const PASSED_ON: [u16; 3] = [400, 413, 503];

/// Whose call it is, and its ID in the log.
pub struct Caller {
    pub computer: Holder,
    pub request: String,
}

/// Who calls and the warning that is due, or the refusal and whom it is for.
type Admitted = Result<(Caller, Option<String>), (Said, String)>;

/// A line of a streamed answer.
pub enum Line {
    /// An event of the model, as JSON on one line that does not name the model.
    Event(String),
    /// The model has said everything.
    Done,
    /// The end of an event.
    Blank,
    /// A comment: a sign of life, without what it says.
    Comment,
    /// Data that is no event of a model. Like everything else nobody knows it goes no further: it
    /// could say anything, such as the model's real name.
    Odd,
    Unknown,
}

/// Where an answer goes: an HTTP reply, or a turn on a computer's socket.
pub trait Exchange: Send {
    /// Ends when nobody waits for the answer any more.
    fn gone(&mut self) -> impl Future<Output = ()> + Send;
    /// The whole answer, or why there is none.
    fn whole(&mut self, said: Said) -> impl Future<Output = ()> + Send;
    /// A streamed answer begins, with these headers.
    fn begin(&mut self, extra: Vec<(&'static str, String)>);
    fn has_begun(&self) -> bool;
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
    /// Where its messages are in `sent`.
    messages: Range<usize>,
    /// What the user said in its request.
    words: String,
}

type Fields<'a> = BTreeMap<String, &'a RawValue>;

/// Of what a call sets for the chat template, what it may.
fn for_the_template(raw: &RawValue) -> String {
    let mut chosen = "{".to_owned();
    let fields = Known::read(raw.get().as_bytes(), &TEMPLATE_FIELDS);
    for (name, value) in fields.map_or_else(|_| Vec::new(), |known| known.fields) {
        if matches!(value.get(), "true" | "false") {
            put(&mut chosen, name, value.get());
        }
    }
    chosen + "}"
}

fn read<T: serde::de::DeserializeOwned>(raw: Option<&&RawValue>) -> Option<T> {
    serde_json::from_str(raw?.get()).ok()
}

/// Whether a field is of its type. A model server may take another for something else: it streams
/// for `"stream": 1`, which here is no stream.
fn is_as_it_must_be(name: &str, value: &RawValue) -> bool {
    let words = value.get();
    let is_word = |value: &RawValue| value.get().starts_with('"');
    let is_object = |value: &RawValue| value.get().starts_with('{');
    let is_integer = || words.parse::<i64>().is_ok();
    let is = |names: &[&str]| names.contains(&name);
    if is(&YES_NO) {
        matches!(words, "true" | "false")
    } else if is(&INTEGERS) {
        is_integer()
    } else if is(&NUMBERS) {
        let is_fraction = words.contains(['.', 'e', 'E']);
        is_integer() || is_fraction && serde_json::from_str::<f64>(words).is_ok()
    } else if is(&WORDS) {
        is_word(value)
    } else if is(&SOME_WORDS) {
        is_word(value) || all(value, is_word)
    } else if is(&CHOICES) {
        is_word(value) || is_object(value)
    } else if is(&OBJECTS) {
        is_object(value)
    } else {
        is(&LISTS_OF_OBJECTS) && all(value, is_object)
    }
}

/// Whether it is a list with something in it.
fn is_filled(raw: Option<&&RawValue>) -> bool {
    let list = raw.and_then(|raw| raw.get().strip_prefix('['));
    list.is_some_and(|list| !list.trim_ascii_start().starts_with(']'))
}

impl Call {
    /// The call with what a computer may choose, and a reply of `most` tokens at the longest. `None`
    /// when it is no chat completion, or holds what the model server might open or take for something
    /// else.
    pub fn read(body: &[u8], most: i64) -> serde_json::Result<Option<Self>> {
        if nests_deeper(body, DEEPEST) {
            return Ok(None);
        }
        let names = [
            &MESSAGES[..],
            &YES_NO,
            &INTEGERS,
            &NUMBERS,
            &WORDS,
            &SOME_WORDS,
            &CHOICES,
            &OBJECTS,
            &LISTS_OF_OBJECTS,
        ];
        let mut fields = Known::read(body, &names.concat())?;
        fields.fields.retain(|(_, value)| value.get() != "null"); // it is not set
        let mut sent = String::with_capacity(body.len() + 256);
        sent.push_str("{\"messages\":[");
        let start = sent.len() - 1;
        let messages = fields.take("messages");
        let Some(messages) = messages.filter(|messages| put_messages(&mut sent, messages)) else {
            return Ok(None);
        };
        let words = request_words(messages);
        sent.push(']');
        let messages = start..sent.len();
        let mut others = fields.fields.iter();
        if !others.all(|(name, value)| is_as_it_must_be(name, value)) {
            return Ok(None);
        }
        let effort: Option<String> = read(fields.get("reasoning_effort").as_ref());
        if effort.is_some() {
            fields.take("reasoning_effort");
        }
        let streams = read(fields.get("stream").as_ref()) == Some(true);
        for name in ["max_tokens", "max_completion_tokens"] {
            let asked = fields.take(name);
            let few = read::<Value>(asked.as_ref()).and_then(|asked| asked.as_i64());
            let few = few.filter(|asked| (1..most).contains(asked));
            if few.is_some() || name == "max_tokens" || asked.is_some() {
                put(&mut sent, name, &few.unwrap_or(most).to_string());
            }
        }
        if streams {
            put(&mut sent, "stream_options", r#"{"include_usage":true}"#);
        }
        for (name, value) in fields.fields {
            if OBJECTS.contains(&name) {
                put(&mut sent, name, &for_the_template(value));
            } else {
                put(&mut sent, name, value.get());
            }
        }
        if !can_be_read(&sent) {
            return Ok(None);
        }
        Ok(Some(Self {
            sent,
            messages,
            words,
            effort,
            streams,
        }))
    }

    /// The effort the Python server may have another word for. One it cannot know goes on as it is.
    fn effort(&self) -> Option<&str> {
        let effort = self.effort.as_deref();
        effort.filter(|effort| effort.len() <= LONGEST_EFFORT)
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
        Spent {
            prompt: guessed_tokens(&self.sent[self.messages.clone()]),
            completion: pieces,
            cached: 0,
        }
    }
}

/// The tokens of a text, when nobody counted them.
pub fn guessed_tokens(text: &str) -> i64 {
    i64::try_from(length_in_python(text).div_ceil(LETTERS_A_TOKEN)).unwrap_or(i64::MAX)
}

/// Adds a field to a JSON object that has no end yet.
pub fn put(object: &mut String, name: &str, value: &str) {
    if !object.ends_with('{') {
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

/// A call that has its turn, and how far the model came with it.
struct UnderWay<'a> {
    caller: &'a Caller,
    call: &'a Call,
    /// It is on its way to the model server, which may have worked on it.
    begins: AtomicBool,
    /// The pieces of the reply so far.
    pieces: AtomicI64,
    /// What was counted for it.
    counted: OnceLock<Spent>,
}

impl UnderWay<'_> {
    fn guess(&self) -> Spent {
        self.call.guess(self.pieces.load(Ordering::Relaxed))
    }

    /// Whether it cost something that nobody counted.
    fn is_owed(&self) -> bool {
        self.begins.load(Ordering::Relaxed) && self.counted.get().is_none()
    }
}

/// How the model's answer to a call ended.
enum Ended {
    /// The computer left before anything was sent to the model server.
    Left,
    /// What it cost could not be kept, so its answer is not given.
    Uncounted,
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
            return (Err(Halt::misplaced()), String::new());
        };
        let (caller, warned) = match self.admitted(&call.bearer, request).await {
            Ok(Ok(admitted)) => admitted,
            Ok(Err((said, account))) => return (Ok(said), account),
            Err(halt) => return (Err(halt), String::new()),
        };
        let account = caller.computer.profile.clone();
        let read = Call::read(&body, self.usage.limits.reply_tokens);
        drop(body); // what goes on is a copy, and its place is free for another
        let call = match read {
            Err(_) | Ok(None) => return (Ok(no_call(&caller)), account),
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
        let answer = said.map_err(|_| Halt(anyhow::anyhow!("the call has no answer")));
        (answer, account)
    }

    /// Lets a computer's call in, or says why not, with the account. An answer near a limit has a
    /// warning. `None` when it could not be told.
    pub(super) async fn admitted(
        self: &Arc<Self>,
        bearer: &str,
        request: &str,
    ) -> Result<Admitted, Halt> {
        let (api, bearer, request) = (Arc::clone(self), bearer.to_owned(), request.to_owned());
        let admitted = spawn_blocking(move || api.admit(&bearer, &request)).await??;
        Ok(admitted)
    }

    fn admit(&self, bearer: &str, request: &str) -> anyhow::Result<Admitted> {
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

    /// Waits in the line for a turn of the model, with what the Python server says of the model. The
    /// error says whether a call of the account runs already.
    async fn turn_of(&self, computer: &Holder, call: &Call) -> Result<(Value, Ticket), bool> {
        let line = &self.life.line;
        let profile = format!("{}:cli", computer.profile);
        if line.holds(&profile) {
            return Err(true);
        }
        let question = Question::Model {
            effort: call.effort(),
        };
        let told = self.link.ask(question).await;
        let told = told.and_then(|told| serde_json::from_slice(&told).ok());
        let asked = Asked {
            profile,
            ..Asked::default()
        };
        let ticket = line.admit(asked, false).await.map_err(|_| false)?;
        ticket.seat(|_| ()).await.map_err(|_| false)?;
        // The wait may have been long: the account or its computer may be gone by now.
        let is_here = || self.life.approved(&computer.profile) && self.is_signed_in(computer);
        if !block_in_place(is_here) {
            return Err(false);
        }
        Ok((told.ok_or(false)?, ticket))
    }

    /// Whether a computer is signed in, as far as anybody knows: sign-ins that cannot be read end nothing.
    fn is_signed_in(&self, computer: &Holder) -> bool {
        self.devices.has(computer).unwrap_or(true)
    }

    /// Ends once a computer or its account may not ask any more, however that came about.
    pub(super) async fn signed_out(&self, computer: &Holder) {
        let left = async {
            while block_in_place(|| self.is_signed_in(computer)) {
                sleep(LOOKS).await;
            }
        };
        tokio::select! {
            () = self.life.revoked(&computer.profile) => {}
            () = left => {}
        }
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
        self.look_ups.recent.said(&caller.computer.id, &call.words);
        let turn = tokio::select! {
            turn = self.turn_of(&caller.computer, call) => turn,
            () = out.gone() => return told.write(caller), // nothing was sent on
        };
        let (name, effort, turn) = match turn {
            Ok((said, turn)) if said["model"].is_string() => {
                let words = |name: &str| said[name].as_str().map(str::to_owned);
                let effort = words("effort").or_else(|| call.effort.clone());
                (words("model").unwrap_or_default(), effort, turn)
            }
            refused => {
                let is_running = matches!(refused, Err(true));
                told.outcome = Outcome::Refused;
                // One that waited for nothing has only its refusal in the log.
                if !is_running {
                    told.write(caller);
                }
                return out.whole(no_turn(caller, is_running)).await;
            }
        };
        told.waited = Some(told.came.elapsed());
        let extra: Vec<_> = warned
            .map(|warned| ("X-Jarvis-Usage-Warning", warned))
            .into_iter()
            .collect();
        let sent = call.to(&name, effort.as_deref());
        let stop = turn.stop.clone();
        let under_way = UnderWay {
            caller,
            call,
            begins: AtomicBool::new(false),
            pieces: AtomicI64::new(0),
            counted: OnceLock::new(),
        };
        let ended = tokio::select! {
            biased; // one that has ended by now is not sent on
            () = stop.wait() => None,
            () = self.signed_out(&caller.computer) => None,
            ended = self.forward(&self.model, &under_way, sent, extra, out) => Some(ended),
        };
        // Or who signs a computer out in time would use the model for nothing.
        if ended.is_none() && under_way.is_owed() {
            self.count(&under_way, under_way.guess()).await;
        }
        // The computer's next call may come as soon as it has all of this one.
        drop(turn);
        let Some(ended) = ended else {
            if out.has_begun() {
                out.end(false).await;
            } else {
                // One that asks again hears why it may not.
                out.whole(no_turn(caller, false)).await;
            }
            told.spent = under_way.counted.get().copied();
            return told.write(caller);
        };
        match ended {
            Ended::Told(said, spent) => {
                let is_answer = spent.is_some() && said.status.is_success();
                told.outcome = if is_answer {
                    Outcome::Ok
                } else {
                    Outcome::Failed
                };
                told.spent = spent;
                out.whole(said).await;
            }
            Ended::Left => out.end(false).await,
            Ended::Uncounted => {
                told.outcome = Outcome::Failed;
                out.end(false).await;
            }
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
        under_way: &UnderWay<'_>,
        sent: Bytes,
        extra: Vec<(&'static str, String)>,
        out: &mut impl Exchange,
    ) -> Ended {
        let UnderWay {
            caller,
            call,
            begins,
            ..
        } = under_way;
        let asked = model.ask(Method::POST, "/chat/completions", sent, begins);
        let reply = if call.streams {
            tokio::select! {
                reply = asked => reply,
                () = out.gone() => {
                    if !begins.load(Ordering::Relaxed) {
                        return Ended::Left;
                    }
                    let spent = under_way.guess();
                    self.count(under_way, spent).await;
                    return Ended::Streamed { whole: false, gone: true, spent };
                }
            }
        } else {
            asked.await // what it costs is known only at its end
        };
        let mut reply = match reply {
            Ok(reply) => reply,
            Err(trouble) if begins.load(Ordering::Relaxed) => {
                return self.unanswered(under_way, &trouble).await;
            }
            Err(trouble) => return Ended::Told(no_answer(caller, &trouble), None),
        };
        if reply.is_refusal() {
            begins.store(false, Ordering::Relaxed); // it costs nothing
            let said = refusal(caller, &mut reply).await;
            if reply.status < 500 {
                model.keep(reply);
            }
            return Ended::Told(said, None);
        }
        if call.streams {
            out.begin(extra);
            return self.stream(model, under_way, reply, out).await;
        }
        let content = match reply.rest().await {
            Ok(content) => content,
            Err(trouble) => return self.unanswered(under_way, &trouble).await,
        };
        let status = reply.status;
        model.keep(reply);
        let fields: Option<Fields<'_>> = serde_json::from_slice(&content).ok();
        let usage = fields.as_ref().and_then(|fields| fields.get("usage"));
        let usage = read::<Value>(usage).filter(|usage| !usage.is_null());
        let spent = usage.map_or_else(|| under_way.guess(), |usage| Spent::read(&usage));
        if !self.count(under_way, spent).await {
            return Ended::Uncounted;
        }
        let Some(fields) = &fields else {
            // Nobody knows what it says, such as the model's real name.
            return Ended::Told(failed(caller, status), Some(spent));
        };
        let mut said = whole(status, unnamed(fields).into());
        said.extra = extra;
        Ended::Told(said, Some(spent))
    }

    /// Charges a call that was sent and got no answer: the model server may have worked on it.
    async fn unanswered(self: &Arc<Self>, under_way: &UnderWay<'_>, trouble: &Trouble) -> Ended {
        let spent = under_way.guess();
        self.count(under_way, spent).await;
        Ended::Told(no_answer(under_way.caller, trouble), Some(spent))
    }

    /// Passes the lines of a streamed answer on as they come. Leaving it ends the model's reply.
    async fn stream(
        self: &Arc<Self>,
        model: &Model,
        under_way: &UnderWay<'_>,
        mut reply: Reply,
        out: &mut impl Exchange,
    ) -> Ended {
        let mut spent = None;
        let mut left = BytesMut::new();
        let (whole, gone) = 'answer: loop {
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
                under_way
                    .pieces
                    .fetch_add(is_piece.into(), Ordering::Relaxed);
                if let (Some(cost), None) = (cost, spent) {
                    // Before the line that says so goes on, so that no call outruns its count.
                    let is_kept = self.count(under_way, cost).await;
                    spent = Some(cost);
                    if !is_kept {
                        break 'answer (false, false);
                    }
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
                let spent = under_way.guess();
                self.count(under_way, spent).await;
                spent
            }
        };
        Ended::Streamed { whole, gone, spent }
    }

    /// Charges an account for a call. False when that could not be kept: then the rest of the answer
    /// is not given, as in the Python server, or calls would be free for as long as it lasts.
    async fn count(self: &Arc<Self>, under_way: &UnderWay<'_>, spent: Spent) -> bool {
        let caller = under_way.caller;
        let _ = under_way.counted.set(spent); // it is kept also when nobody waits for that
        let (api, computer) = (Arc::clone(self), caller.computer.clone());
        let counted = spawn_blocking(move || {
            let Holder { id, profile } = &computer;
            api.usage.record(profile, spent, id, "cli")
        });
        let is_kept = matches!(counted.await, Ok(Ok(())));
        if !is_kept {
            Event::new(Level::Error, "web.refused", "A call was not counted")
                .request(&caller.request)
                .code("account", &caller.computer.profile)
                .code("what", "gateway-count")
                .code("reason", "usage-file")
                .outcome(Outcome::Failed)
                .write();
        }
        is_kept
    }
}

/// What a line cost, whether it is a piece of the reply, and the line to pass on.
fn event(line: &str) -> (Option<Spent>, bool, Line) {
    let Some(data) = line.strip_prefix("data:").map(str::trim) else {
        let line = match line.as_bytes().first() {
            None => Line::Blank,
            Some(b':') => Line::Comment,
            Some(_) => Line::Unknown,
        };
        return (None, false, line);
    };
    if data == "[DONE]" {
        return (None, false, Line::Done);
    }
    let Ok(fields) = serde_json::from_str::<Fields<'_>>(data) else {
        return (None, false, Line::Odd);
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

pub fn no_call(caller: &Caller) -> Said {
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
        Trouble::Lost | Trouble::Elsewhere | Trouble::Untrusted => {
            let words = TEXTS.at("model_silent").words();
            refused(caller, StatusCode::BAD_GATEWAY, "upstream", words)
        }
    }
}

/// What a computer hears when the model server answered with something of its own.
fn failed(caller: &Caller, status: u16) -> Said {
    failure(&caller.request, &caller.computer.profile, Some(status));
    let words = TEXTS.at("model_failed").words();
    Said::json(
        StatusCode::BAD_GATEWAY,
        &json!({"error": {"message": words, "type": "upstream"}}),
    )
}

/// What a computer hears when the model server refused its call.
async fn refusal(caller: &Caller, reply: &mut Reply) -> Said {
    if !PASSED_ON.contains(&reply.status) {
        return failed(caller, reply.status);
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
            said.body = Content::Pieces(
                Pieces {
                    size: None,
                    taken,
                    until: None,
                }
                .into(),
            );
            said.extra = extra;
            let _ = first.send(said);
        }
    }

    fn has_begun(&self) -> bool {
        self.first.is_none()
    }

    fn line(&mut self, line: Line) {
        match line {
            Line::Event(event) => {
                self.held.extend_from_slice(b"data: ");
                self.held.extend_from_slice(event.as_bytes());
            }
            Line::Done => self.held.extend_from_slice(b"data: [DONE]"),
            Line::Blank => {}
            Line::Comment => self.held.extend_from_slice(b":"),
            Line::Odd | Line::Unknown => return,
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_call_goes_on_as_the_shared_cases_say() {
        let cases = include_str!("../../../../../contracts/cases/model_calls.json");
        let cases: Vec<Value> = serde_json::from_str(cases).unwrap();
        for case in cases {
            let call = Call::read(case["call"].to_string().as_bytes(), 1000).unwrap();
            let sent = call.map_or(Value::Null, |call| {
                let effort = call.effort.clone();
                let sent = call.to("the owner's", effort.as_deref());
                let mut sent: Value = serde_json::from_slice(&sent).unwrap();
                let model = sent.as_object_mut().unwrap().remove("model");
                assert_eq!(model, Some(json!("the owner's")));
                sent
            });
            assert_eq!(sent, case["sent"], "{}", case["why"]);
        }
    }
}
