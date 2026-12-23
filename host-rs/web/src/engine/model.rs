//! One question to the model server and its answer. `jarvis/model.py` and `jarvis_host/enginelink.py`
//! in Rust, as far as a web request needs them.
//!
//! The engine names what to send, never where. The server, its key, the sampling and the name of the
//! effort are this server's own.

use std::{
    collections::{BTreeMap, HashMap},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use bytes::Bytes;
use http::Method;
use jarvis_contracts::{Json, TEXTS};
use jarvis_program::{
    log::{Event, Level, Outcome},
    pyjson::dumps,
};
use jarvis_tools_web::service::json as read_json;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use tokio::time::{sleep, timeout};

use crate::{
    api::gateway::model::{Model, Reply, Trouble},
    store::usage::Spent,
};

const SAID: Json = TEXTS.at("model");
const NO_ROOM: &str = SAID.at("too_long").words();
const NO_ANSWER: &str = SAID.at("no_answer").words();
/// The engine's own limits for a reply and for thinking.
const MOST_THINKING: u64 = 32_768;
const MOST_TOKENS: u64 = 65_536 + MOST_THINKING;
/// How long the model may take over a question of the filter, once it is this request's turn.
const JUDGES: Duration = Duration::from_secs(20);
/// Before the one retry when another machine dropped the connection.
const PAUSE: Duration = Duration::from_millis(500);
/// How long a server on this PC may take to come back, how often it is asked, and for how long.
const COMES_BACK: Duration = Duration::from_secs(30);
const ASKED_EVERY: Duration = Duration::from_secs(1);
const LOOKS: Duration = Duration::from_secs(5);
/// Strata's own words for a request that does not fit, and for an engine that takes no `logit_bias`.
const TOO_LONG: &str = "exceeds the context window";
const NO_BIAS: &str = "does not support token biases";

/// What it answers when the same request may be taken later: too slow, too early, too many.
const PASSING: [u16; 3] = [408, 425, 429];

/// What a call to the model server says of the model besides the question.
#[derive(Clone, Debug, Deserialize)]
pub struct Served {
    pub name: String,
    /// `None` leaves it to the model.
    pub temperature: Option<f64>,
    pub thinking_temperature: Option<f64>,
    pub logit_bias: Map<String, Value>,
    /// The model's own word for each effort.
    pub efforts: HashMap<String, String>,
    /// The longest a whole answer may take.
    pub patience_s: f64,
    pub is_remote: bool,
}

/// A question, without what `Served` says.
#[derive(Debug)]
pub struct Question {
    messages: Vec<Value>,
    tools: Vec<Value>,
    /// Which tool must be called, if any.
    choice: Value,
    /// The longest answer in tokens, thinking included.
    most: u64,
    /// The effort in Jarvis's words, and the most tokens of it.
    thinking: Option<(String, u64)>,
    /// It has a fixed choice of answers.
    is_exact: bool,
    /// The answer to the user's own request, not a summary or a check beside it. It is heard as it
    /// is written.
    pub is_the_reply: bool,
    /// None for as long as the server may take.
    patience: Option<Duration>,
    is_pinned: bool,
}

#[derive(Serialize)]
struct Sent<'a> {
    model: &'a str,
    messages: &'a [Value],
    max_tokens: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    temperature: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    logit_bias: Option<&'a Map<String, Value>>,
    reasoning_effort: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    chat_template_kwargs: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    reasoning_budget_tokens: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tools: Option<&'a [Value]>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tool_choice: Option<&'a Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    stream: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    stream_options: Option<Value>,
    /// Strata's mark for the tools and the first so many messages, which it then never forgets.
    #[serde(skip_serializing_if = "Option::is_none")]
    strata_prefix: Option<Value>,
}

fn named(tool: &str) -> Value {
    json!({"type": "function", "function": {"name": tool}})
}

fn count(value: &Value, most: u64) -> Option<u64> {
    let count = value.as_u64().filter(|count| *count > 0);
    count.map(|count| count.min(most))
}

/// The objects of a list. Anything else in it is left out.
fn objects(list: Value) -> Vec<Value> {
    let Value::Array(mut list) = list else {
        return Vec::new();
    };
    list.retain(Value::is_object);
    list
}

/// Of a picture only its own bytes pass, never an address.
fn is_shown(part: &Value) -> bool {
    let address = part["image_url"]["url"].as_str().unwrap_or_default();
    match part["type"].as_str() {
        Some("image_url") => address.starts_with("data:image/"),
        Some("text") => part["text"].is_string(),
        _ => false,
    }
}

impl Question {
    /// The one that the engine asks for with a `model_call`. Of its body only the messages, the tools
    /// and the limits are read.
    pub fn of_engine(mut body: Value, patience: Duration) -> Self {
        let mut messages = objects(body["messages"].take());
        for content in messages.iter_mut().filter_map(|it| it.get_mut("content")) {
            if !matches!(content, Value::String(_) | Value::Null) {
                let mut parts = objects(content.take());
                parts.retain(is_shown);
                *content = parts.into();
            }
        }
        let effort = body["reasoning_effort"].as_str();
        let effort = effort.filter(|effort| ["low", "medium", "high"].contains(effort));
        let budget = count(&body["reasoning_budget_tokens"], MOST_THINKING);
        let choice = &body["tool_choice"];
        let choice = match choice["function"]["name"].as_str() {
            _ if choice == "required" => choice.clone(),
            Some(tool) => named(tool),
            None => "auto".into(),
        };
        Self {
            most: count(&body["max_tokens"], MOST_TOKENS).unwrap_or(MOST_TOKENS),
            thinking: effort.map(str::to_owned).zip(budget),
            is_exact: body["temperature"].as_f64() == Some(0.0),
            is_the_reply: body["stream"] == true,
            tools: objects(body["tools"].take()),
            messages,
            choice,
            patience: Some(patience),
            is_pinned: false,
        }
    }

    /// One of this server's own, which `tool` answers.
    pub fn of_ours(messages: Value, tool: Value, most: u64, patience: Duration) -> Self {
        Self {
            messages: objects(messages),
            choice: named(tool["function"]["name"].as_str().unwrap_or_default()),
            tools: vec![tool],
            most,
            thinking: None,
            is_exact: true,
            is_the_reply: false,
            patience: Some(patience),
            is_pinned: false,
        }
    }

    /// One of `jarvis_filter`, which holds the messages, the only tool and how long the answer may be.
    pub fn of_the_filter(mut question: Value) -> Self {
        let most = question["max_tokens"].as_u64().unwrap_or_default();
        let (messages, tool) = (question["messages"].take(), question["tool"].take());
        Self::of_ours(messages, tool, most, JUDGES)
    }

    /// The same, with its rules and its tool kept in the model server's memory for good, so that the
    /// next one like it is read from its own words on.
    pub fn pinned(self) -> Self {
        Self {
            is_pinned: true,
            ..self
        }
    }

    fn body(&self, served: &Served, has_bias: bool) -> serde_json::Result<Bytes> {
        let thinks = self.thinking.as_ref().map(|(_, tokens)| *tokens);
        let effort = self.thinking.as_ref().map(|(effort, _)| {
            let own = served.efforts.get(effort);
            own.unwrap_or(effort).as_str()
        });
        let has_tools = !self.tools.is_empty();
        let sent = Sent {
            model: &served.name,
            messages: &self.messages,
            // The answer keeps at least one token of its own.
            max_tokens: self.most.max(thinks.unwrap_or_default() + 1),
            temperature: match (thinks, self.is_exact) {
                (Some(_), _) => served.thinking_temperature,
                (None, true) => Some(0.0),
                (None, false) => served.temperature,
            },
            logit_bias: has_bias.then_some(&served.logit_bias),
            reasoning_effort: effort.unwrap_or("none"),
            chat_template_kwargs: thinks.is_none().then(|| json!({"enable_thinking": false})),
            reasoning_budget_tokens: thinks,
            tools: has_tools.then_some(&self.tools),
            tool_choice: has_tools.then_some(&self.choice),
            stream: self.is_the_reply.then_some(true),
            stream_options: self.is_the_reply.then(|| json!({"include_usage": true})),
            strata_prefix: self.is_pinned.then(|| json!({"messages": 1})),
        };
        serde_json::to_vec(&sent).map(Bytes::from)
    }
}

/// A piece of an answer as it is written.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Piece<'a> {
    /// What the model does now, when the piece tells: `thinking`, `reply` or the name of a tool.
    pub doing: Option<&'a str>,
    /// How long it is.
    pub chars: usize,
}

/// Why there is no answer.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Failed {
    /// The request or this question was stopped.
    Stopped,
    /// The question does not fit into the model's window.
    TooLong,
    /// The server will not take this request, however often it is asked, or cannot come back by itself:
    /// it was turned off, its file is gone, or it has no room.
    Lasting,
    Lost,
}

impl Failed {
    /// As a `model_error` tells the engine.
    pub fn told(self) -> Value {
        match self {
            Self::Stopped => json!({"text": "Stopped.", "code": "stopped"}),
            Self::TooLong => {
                json!({"text": NO_ROOM, "code": "context"})
            }
            Self::Lasting | Self::Lost => json!({
                "text": NO_ANSWER,
                "code": "model",
                "passing": self == Self::Lost,
            }),
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Stopped => "stopped",
            Self::TooLong => "context",
            Self::Lasting => "lasting",
            Self::Lost => "lost",
        }
    }
}

/// An answer in the shape the model server sends one, for the engine.
pub fn completion(answer: &Value) -> Value {
    let mut message = answer.as_object().cloned().unwrap_or_default();
    let mut beside = ["finish_reason", "usage", "timings"].map(|name| message.remove(name));
    for call in message
        .get_mut("tool_calls")
        .and_then(Value::as_array_mut)
        .into_iter()
        .flatten()
    {
        // Some servers send them read already.
        if let Some(arguments) = call.pointer_mut("/function/arguments")
            && arguments.is_object()
        {
            *arguments = dumps(arguments).into();
        }
    }
    let has_calls = message.get("tool_calls").and_then(Value::as_array);
    let ends = if has_calls.is_some_and(|calls| !calls.is_empty()) {
        "tool_calls"
    } else {
        "stop"
    };
    json!({
        "choices": [{
            "message": message,
            "finish_reason": beside[0].take().filter(|it| it != "").unwrap_or_else(|| ends.into()),
        }],
        "usage": beside[1].take().unwrap_or_else(|| json!({})),
    })
}

/// Why one try brought nothing.
enum No {
    /// The connection could not be made, or it broke.
    Dropped(Trouble),
    Refused(u16, String),
    /// What came is not an answer.
    Unreadable,
}

type IsLasting = Box<dyn Fn(&Trouble) -> bool + Send + Sync>;

/// Asks the model server for as long as it serves the same model.
pub struct Client {
    model: Arc<Model>,
    served: Served,
    /// Whether a server on this PC that cannot be asked is not waited for.
    is_lasting: IsLasting,
    /// Its engine refused a bias once. It is only a nudge, so it is never sent again.
    is_unbiased: AtomicBool,
}

/// Who listens while an answer is written.
struct Heard<'a> {
    began: Instant,
    first: Option<Duration>,
    /// Nothing is written while there is an answer or a reason for none.
    is_open: bool,
    hear: &'a mut (dyn FnMut(Piece<'_>) + Send),
}

impl Heard<'_> {
    fn piece(&mut self, doing: Option<&str>, words: &str) {
        self.first.get_or_insert_with(|| self.began.elapsed());
        let chars = words.chars().count();
        (self.hear)(Piece { doing, chars });
    }

    /// Writes the one line of a call into the log, without anybody's words.
    fn ended(&mut self, said: Result<&Value, Failed>) {
        self.is_open = false;
        let (level, outcome) = match said {
            Ok(_) => (Level::Info, Outcome::Ok),
            Err(Failed::Stopped) => (Level::Info, Outcome::Stopped),
            Err(_) => (Level::Warning, Outcome::Failed),
        };
        let mut line = Event::new(level, "model.call.ended", "A model call ended")
            .outcome(outcome)
            .took(self.began.elapsed());
        if let Some(first) = self.first {
            let first = u64::try_from(first.as_millis()).unwrap_or(u64::MAX);
            line = line.count("first_ms", first);
        }
        match said {
            Ok(answer) => {
                let spent = Spent::read(&answer["usage"]);
                let calls = answer["tool_calls"].as_array().map_or(0, Vec::len);
                let tokens = |count: i64| u64::try_from(count).unwrap_or_default();
                line = line
                    .count("prompt_tokens", tokens(spent.prompt))
                    .count("cached_tokens", tokens(spent.cached))
                    .count("completion_tokens", tokens(spent.completion))
                    .count("tool_calls", calls as u64);
                if let Some(ends) = answer["finish_reason"].as_str() {
                    line = line.code("finish", ends);
                }
            }
            Err(Failed::Stopped) => {}
            Err(why) => line = line.error(why.name()),
        }
        line.write();
    }
}

impl Drop for Heard<'_> {
    /// Nobody waits for the answer any more.
    fn drop(&mut self) {
        if self.is_open {
            self.ended(Err(Failed::Stopped));
        }
    }
}

impl Client {
    /// The longest it may take over an answer, in seconds.
    pub fn patience_s(&self) -> f64 {
        self.served.patience_s
    }

    pub fn new(model: Arc<Model>, served: Served, is_lasting: IsLasting) -> Self {
        Self {
            model,
            served,
            is_lasting,
            is_unbiased: AtomicBool::new(false),
        }
    }

    /// The message the model answers with, `finish_reason`, `usage` and `timings` beside it. Dropping
    /// this ends the connection, and with it the work of the model server.
    pub async fn ask(
        &self,
        question: &Question,
        hear: &mut (dyn FnMut(Piece<'_>) + Send),
    ) -> Result<Value, Failed> {
        let mut heard = Heard {
            began: Instant::now(),
            first: None,
            is_open: true,
            hear,
        };
        let whole = Duration::try_from_secs_f64(self.served.patience_s).unwrap_or_default();
        let limit = question.patience.map_or(whole, |own| own.min(whole));
        let said = timeout(limit, self.tried(question, &mut heard)).await;
        let said = said.unwrap_or(Err(Failed::Lost));
        heard.ended(said.as_ref().map_err(|why| *why));
        said
    }

    /// Tries once more after a dropped connection, unless a piece of the answer was heard already.
    async fn tried(&self, question: &Question, heard: &mut Heard<'_>) -> Result<Value, Failed> {
        let mut has_bias =
            !self.served.logit_bias.is_empty() && !self.is_unbiased.load(Ordering::Relaxed);
        let mut is_second = false;
        loop {
            match self.exchange(question, has_bias, heard).await {
                Ok(answer) => return Ok(answer),
                Err(No::Refused(_, why)) if has_bias && why.contains(NO_BIAS) => {
                    self.is_unbiased.store(true, Ordering::Relaxed);
                    has_bias = false;
                }
                Err(No::Refused(400, why)) if why.contains(TOO_LONG) => {
                    return Err(Failed::TooLong);
                }
                Err(No::Refused(status @ 400..500, _)) if !PASSING.contains(&status) => {
                    return Err(Failed::Lasting);
                }
                Err(No::Refused(..) | No::Unreadable) => return Err(Failed::Lost),
                Err(No::Dropped(why)) => {
                    if !self.served.is_remote && (self.is_lasting)(&why) {
                        return Err(Failed::Lasting);
                    }
                    if is_second || heard.first.is_some() {
                        return Err(Failed::Lost);
                    }
                    is_second = true;
                    if self.served.is_remote {
                        sleep(PAUSE).await;
                    } else {
                        let _ = timeout(COMES_BACK, self.comes_back()).await;
                    }
                }
            }
        }
    }

    /// Waits until the server answers at all. It loads and writes nothing for this.
    async fn comes_back(&self) {
        loop {
            let begins = AtomicBool::new(false);
            let looks = self
                .model
                .ask(Method::GET, "/models", Bytes::new(), &begins);
            if let Ok(Ok(reply)) = timeout(LOOKS, looks).await
                && !reply.is_refusal()
            {
                return;
            }
            sleep(ASKED_EVERY).await;
        }
    }

    async fn exchange(
        &self,
        question: &Question,
        has_bias: bool,
        heard: &mut Heard<'_>,
    ) -> Result<Value, No> {
        let body = question.body(&self.served, has_bias);
        let body = body.map_err(|_| No::Unreadable)?;
        let begins = AtomicBool::new(false);
        let asked = self
            .model
            .ask(Method::POST, "/chat/completions", body, &begins);
        let mut reply = asked.await.map_err(No::Dropped)?;
        if !(200..300).contains(&reply.status) {
            let why = reply.rest().await.map_err(No::Dropped)?;
            let why = String::from_utf8_lossy(&why).into_owned();
            return Err(No::Refused(reply.status, why));
        }
        if question.is_the_reply {
            return streamed(&mut reply, heard).await;
        }
        let said = reply.rest().await.map_err(No::Dropped)?;
        let mut said: Map<String, Value> = read_json(&said).ok_or(No::Unreadable)?;
        let choices = said.get_mut("choices").and_then(Value::as_array_mut);
        let choices = choices.into_iter().flatten();
        let choice = choices.into_iter().find(|choice| choice.is_object());
        let mut choice = choice.map(Value::take).unwrap_or_default();
        let Value::Object(mut message) = choice["message"].take() else {
            return Err(No::Unreadable);
        };
        let ends = choice["finish_reason"].take();
        if ends.is_string() {
            message.insert("finish_reason".into(), ends);
        }
        for name in ["usage", "timings"] {
            if let Some(counts) = said.remove(name).filter(Value::is_object) {
                message.insert(name.into(), counts);
            }
        }
        Ok(message.into())
    }
}

/// Reads an answer that comes in pieces, each told as it comes.
async fn streamed(reply: &mut Reply, heard: &mut Heard<'_>) -> Result<Value, No> {
    let mut answer = Assembly::default();
    let mut rest = Vec::new();
    loop {
        let piece = reply.piece().await.map_err(No::Dropped)?;
        let is_last = piece.is_none();
        let piece = piece.unwrap_or_else(|| Bytes::from_static(b"\n"));
        let end = piece.iter().rposition(|byte| *byte == b'\n');
        let (lines, begun) = piece.split_at(end.map_or(0, |end| end + 1));
        if !lines.is_empty() {
            rest.extend_from_slice(lines);
            for line in std::mem::take(&mut rest).split(|byte| *byte == b'\n') {
                let Some(data) = line.strip_prefix(b"data:") else {
                    continue;
                };
                let data = data.trim_ascii();
                if data == b"[DONE]" {
                    return answer.message();
                }
                answer.add(&read_json(data).ok_or(No::Unreadable)?, heard)?;
            }
        }
        rest.extend_from_slice(begun);
        if is_last {
            return answer.message();
        }
    }
}

/// An answer put together from its pieces.
#[derive(Default)]
struct Assembly {
    content: String,
    thinking: String,
    calls: BTreeMap<i64, Call>,
    ends: Option<String>,
    usage: Option<Value>,
    timings: Option<Value>,
}

#[derive(Default)]
struct Call {
    id: String,
    name: String,
    arguments: String,
}

impl Assembly {
    fn add(&mut self, event: &Value, heard: &mut Heard<'_>) -> Result<(), No> {
        for (name, kept) in [("usage", &mut self.usage), ("timings", &mut self.timings)] {
            if event[name].is_object() {
                *kept = Some(event[name].clone());
            }
        }
        let choices = event["choices"].as_array().into_iter().flatten();
        let Some(choice) = choices.into_iter().find(|choice| choice.is_object()) else {
            return Ok(());
        };
        let delta = &choice["delta"];
        let words = |value: &'_ Value| value.as_str().unwrap_or_default().to_owned();
        let parts = delta["tool_calls"].as_array().into_iter().flatten();
        let parts: Vec<_> = parts.filter(|part| part.is_object()).collect();
        let indexes: Option<Vec<_>> = parts.iter().map(|part| part["index"].as_i64()).collect();
        let indexes = indexes.ok_or(No::Unreadable)?;
        let thought = words(&delta["reasoning_content"]);
        if !thought.is_empty() {
            self.thinking.push_str(&thought);
            heard.piece(Some("thinking"), &thought);
        }
        let text = words(&delta["content"]);
        if !text.is_empty() {
            self.content.push_str(&text);
            heard.piece(Some("reply"), &text);
        }
        for (part, index) in parts.into_iter().zip(indexes) {
            let call = self.calls.entry(index).or_default();
            if let Some(id) = part["id"].as_str() {
                call.id = id.to_owned();
            }
            let name = words(&part["function"]["name"]);
            let arguments = words(&part["function"]["arguments"]);
            call.name.push_str(&name);
            call.arguments.push_str(&arguments);
            let doing = (!name.is_empty()).then_some(name.as_str());
            heard.piece(doing, &format!("{name}{arguments}"));
        }
        if let Some(ends) = choice["finish_reason"].as_str() {
            self.ends = Some(ends.to_owned());
        }
        Ok(())
    }

    /// The whole message. One that was cut off before its end is none.
    fn message(self) -> Result<Value, No> {
        let ends = self.ends.ok_or(No::Unreadable)?;
        let mut message = json!({"role": "assistant", "content": self.content});
        if !self.thinking.is_empty() {
            message["reasoning_content"] = self.thinking.into();
        }
        if !self.calls.is_empty() {
            let calls = self.calls.into_values().map(|call| {
                json!({
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                })
            });
            message["tool_calls"] = calls.collect();
        }
        if !ends.is_empty() {
            message["finish_reason"] = ends.into();
        }
        for (name, counts) in [("usage", self.usage), ("timings", self.timings)] {
            if let Some(counts) = counts.filter(|counts| counts != &json!({})) {
                message[name] = counts;
            }
        }
        Ok(message)
    }
}

#[cfg(test)]
pub mod tests {
    use std::{collections::VecDeque, sync::Mutex};

    use anyhow::Context as _;
    use tokio::{
        io::{AsyncReadExt as _, AsyncWriteExt as _},
        net::{TcpListener, TcpStream},
    };

    use super::*;
    use crate::api::gateway::model::Told;

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");

    pub fn cases(part: &str) -> anyhow::Result<Vec<Value>> {
        let cases = serde_json::from_str::<Value>(CASES)?[part].take();
        let cases = cases.as_array().context("the cases are missing")?;
        assert!(!cases.is_empty());
        Ok(cases.clone())
    }

    /// What a stand-in for the model server does with a question.
    #[derive(Clone, Debug)]
    pub enum Does {
        Says(u64, String),
        /// This much of an answer, and then nothing.
        Hangs(String),
        /// This much, and then the connection ends.
        Drops(String),
    }

    #[derive(Default)]
    struct Seen {
        asked: Vec<Value>,
        /// Connections that ended before the answer was whole.
        left: usize,
    }

    /// A stand-in for the model server. It does what it is told, one after the other.
    #[derive(Clone)]
    pub struct Stand {
        does: Arc<Mutex<VecDeque<Does>>>,
        seen: Arc<Mutex<Seen>>,
        /// How many bytes it sends at once.
        piece: usize,
        port: u16,
    }

    impl Stand {
        pub async fn new(does: impl IntoIterator<Item = Does>, piece: usize) -> Self {
            let door = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let stand = Self {
                does: Arc::new(Mutex::new(does.into_iter().collect())),
                seen: Arc::default(),
                piece,
                port: door.local_addr().unwrap().port(),
            };
            let own = stand.clone();
            tokio::spawn(async move {
                while let Ok((stream, _)) = door.accept().await {
                    let own = own.clone();
                    tokio::spawn(async move { own.serves(stream).await });
                }
            });
            stand
        }

        async fn serves(&self, mut stream: TcpStream) {
            let mut head = Vec::new();
            while !head.ends_with(b"\r\n\r\n") {
                let Ok(byte) = stream.read_u8().await else {
                    return;
                };
                head.push(byte);
            }
            let head = String::from_utf8(head).unwrap().to_lowercase();
            if head.starts_with("get /v1/models ") {
                let _ = stream
                    .write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
                    .await;
                return;
            }
            assert!(head.starts_with("post /v1/chat/completions "), "{head}");
            assert!(head.contains("\r\nauthorization: bearer k\r\n"), "{head}");
            let length = head.split("content-length: ").nth(1).unwrap();
            let length = length.split("\r\n").next().unwrap().parse().unwrap();
            let mut body = vec![0; length];
            stream.read_exact(&mut body).await.unwrap();
            let asked = serde_json::from_slice(&body).unwrap();
            self.seen.lock().unwrap().asked.push(asked);
            let does = self.does.lock().unwrap().pop_front();
            let does = does.expect("a question nobody expected");
            let waits = matches!(does, Does::Hangs(_));
            let (status, words, length) = match does {
                Does::Says(status, words) => (status, words.clone(), words.len()),
                Does::Hangs(words) | Does::Drops(words) if words.is_empty() => (0, words, 0),
                Does::Hangs(words) => (200, words, usize::MAX >> 8),
                Does::Drops(words) => (200, words.clone(), words.len() + 9),
            };
            if status != 0 {
                let head = format!("HTTP/1.1 {status} X\r\nContent-Length: {length}\r\n\r\n");
                stream.write_all(head.as_bytes()).await.unwrap();
            }
            for piece in words.as_bytes().chunks(self.piece) {
                if stream.write_all(piece).await.is_err() {
                    break;
                }
                stream.flush().await.unwrap();
                tokio::task::yield_now().await;
            }
            if waits {
                // It ends when nobody waits for the answer any more.
                let _ = stream.read(&mut [0]).await;
                self.seen.lock().unwrap().left += 1;
            }
        }

        pub fn asked(&self) -> Vec<Value> {
            self.seen.lock().unwrap().asked.clone()
        }

        pub fn left(&self) -> usize {
            self.seen.lock().unwrap().left
        }

        pub fn client(&self, served: Served, is_lasting: bool) -> Client {
            let model = Model::try_from(Told {
                address: format!("http://127.0.0.1:{}/v1", self.port),
                key: "k".to_owned(),
                patience_s: 5.0,
                connect_s: 2.0,
                is_remote: false,
                certificates: std::path::PathBuf::new(),
            });
            let model = Arc::new(model.unwrap());
            Client::new(model, served, Box::new(move |_| is_lasting))
        }
    }

    pub fn served(case: &Value) -> Served {
        let words = |name: &str, usual: [&str; 3]| -> Vec<String> {
            let given = case[name].as_array();
            given.map_or_else(
                || usual.map(str::to_owned).to_vec(),
                |given| {
                    let given = given.iter().filter_map(Value::as_str);
                    given.map(str::to_owned).collect()
                },
            )
        };
        let efforts = ["low", "medium", "high"];
        let own = words("efforts", efforts);
        Served {
            name: "served".to_owned(),
            temperature: case["temperature"].as_f64(),
            thinking_temperature: case["thinking_temperature"].as_f64(),
            logit_bias: case["logit_bias"].as_object().cloned().unwrap_or_default(),
            efforts: efforts.map(str::to_owned).into_iter().zip(own).collect(),
            patience_s: 5.0,
            is_remote: false,
        }
    }

    pub fn question(body: Value) -> Question {
        Question::of_engine(body, Duration::from_secs(5))
    }

    fn whole(words: &str) -> String {
        let event = json!({"choices": [{"delta": {"content": words}, "finish_reason": "stop"}]});
        format!("data: {event}\n\ndata: [DONE]\n\n")
    }

    /// Asks for a reply that is heard as it is written. Returns also how much of it was.
    async fn asks(client: &Client) -> (Result<Value, Failed>, usize) {
        let mut chars = 0;
        let mut hear = |piece: Piece<'_>| chars += piece.chars;
        let question = question(json!({"messages": [], "stream": true}));
        let said = client.ask(&question, &mut hear).await;
        (said.map(|said| said["content"].clone()), chars)
    }

    #[test]
    fn a_question_is_sent_as_in_python() -> anyhow::Result<()> {
        for case in cases("asked")? {
            let served = served(&case);
            let has_bias = !served.logit_bias.is_empty();
            let sent = question(case["body"].clone()).body(&served, has_bias)?;
            let sent: Value = serde_json::from_slice(&sent)?;
            assert_eq!(sent, case["sent"], "{case}");
        }
        Ok(())
    }

    #[tokio::test]
    async fn an_answer_is_read_as_in_python_however_it_is_cut() -> anyhow::Result<()> {
        for case in cases("answered")? {
            let words = case["said"].as_str().context("words")?;
            let status = case["status"].as_u64().context("a status")?;
            for piece in [1, 7, 1 << 20] {
                let stand = Stand::new([Does::Says(status, words.to_owned())], piece).await;
                let client = stand.client(served(&case), false);
                let asked = question(json!({"messages": [], "stream": case["streams"]}));
                let mut heard = Vec::new();
                let mut hear = |piece: Piece<'_>| heard.push(json!([piece.doing, piece.chars]));
                let said = client.ask(&asked, &mut hear).await;
                let comes = match said {
                    Ok(said) => {
                        let told = completion(&said);
                        json!({"heard": heard, "answer": said, "told": told})
                    }
                    Err(why) => json!({"heard": heard, "failed": why.told()}),
                };
                assert_eq!(comes, case["comes"], "{piece}: {case}");
            }
        }
        Ok(())
    }

    #[tokio::test]
    async fn a_dropped_connection_is_tried_once_more_until_something_was_heard() {
        let none = String::new;
        let half = whole("herons").replace("data: [DONE]\n\n", "");
        for (does, said, times) in [
            (
                vec![Does::Drops(none()), Does::Says(200, whole("yes"))],
                Ok("yes"),
                2,
            ),
            (
                vec![Does::Drops(none()), Does::Drops(none())],
                Err(Failed::Lost),
                2,
            ),
            (vec![Does::Drops(half)], Err(Failed::Lost), 1),
        ] {
            let stand = Stand::new(does, 1 << 20).await;
            let (answer, _) = asks(&stand.client(served(&json!({})), false)).await;
            assert_eq!(answer, said.map(Value::from));
            assert_eq!(stand.asked().len(), times);
        }
    }

    #[tokio::test]
    async fn a_model_that_cannot_come_back_is_not_waited_for() {
        let stand = Stand::new([Does::Drops(String::new())], 1).await;
        let (answer, _) = asks(&stand.client(served(&json!({})), true)).await;
        assert_eq!(answer, Err(Failed::Lasting));
        assert_eq!(Failed::Lasting.told()["passing"], false);
        assert_eq!(stand.asked().len(), 1);
    }

    #[tokio::test]
    async fn who_does_not_wait_for_a_server_that_is_off_still_tries_a_lost_connection_again() {
        let is_off = |why: &Trouble| *why == Trouble::Unreached;
        let does = [Does::Drops(String::new()), Does::Says(200, whole("yes"))];
        let stand = Stand::new(does, 1 << 20).await;
        let mut client = stand.client(served(&json!({})), false);
        client.is_lasting = Box::new(is_off);
        assert_eq!(asks(&client).await.0, Ok("yes".into()));
        assert_eq!(stand.asked().len(), 2);

        let mut off = Stand::new([], 1).await;
        // Nobody listens there any more.
        let free = TcpListener::bind("127.0.0.1:0").await.unwrap();
        off.port = free.local_addr().unwrap().port();
        drop(free);
        let mut client = off.client(served(&json!({})), false);
        client.is_lasting = Box::new(is_off);
        assert_eq!(asks(&client).await.0, Err(Failed::Lasting));
    }

    #[test]
    fn only_a_pinned_question_marks_its_rules_and_its_tool() -> anyhow::Result<()> {
        let asked = || {
            let messages = json!([{"role": "system"}, {"role": "user"}]);
            let tool = json!({"type": "function", "function": {"name": "verdict"}});
            Question::of_the_filter(json!({"messages": messages, "tool": tool, "max_tokens": 9}))
        };
        let served = served(&json!({}));
        let sent: Value = serde_json::from_slice(&asked().body(&served, false)?)?;
        let mut pinned: Value = serde_json::from_slice(&asked().pinned().body(&served, false)?)?;
        assert_eq!(pinned["strata_prefix"], json!({"messages": 1}));
        pinned.as_object_mut().unwrap().remove("strata_prefix");
        assert_eq!(pinned, sent);
        Ok(())
    }

    #[tokio::test]
    async fn a_refused_bias_is_never_sent_again() {
        let no = format!("this engine {NO_BIAS}");
        let yes = Does::Says(200, whole("yes"));
        let stand = Stand::new([Does::Says(400, no), yes.clone(), yes], 1 << 20).await;
        let client = stand.client(served(&json!({"logit_bias": {"12": -100.0}})), false);
        for _ in 0..2 {
            assert_eq!(asks(&client).await.0, Ok("yes".into()));
        }
        let asked = stand.asked();
        let has_bias = asked.iter().map(|asked| asked.get("logit_bias").is_some());
        assert_eq!(has_bias.collect::<Vec<_>>(), [true, false, false]);
    }

    #[tokio::test]
    async fn an_answer_that_takes_too_long_is_given_up() {
        let begun = "data: {\"choices\":[{\"delta\":{\"content\":\"Grey\"}}]}\n";
        for (begun, chars, patience_s) in [("", 0, 0.3), (begun, 4, 2.0)] {
            let stand = Stand::new([Does::Hangs(begun.to_owned())], 1 << 20).await;
            let quick = Served {
                patience_s,
                ..served(&json!({}))
            };
            let client = stand.client(quick, false);
            assert_eq!(asks(&client).await, (Err(Failed::Lost), chars));
            let left = async {
                while stand.left() == 0 {
                    tokio::task::yield_now().await;
                }
            };
            // The server is not left at work on it.
            timeout(Duration::from_secs(5), left).await.unwrap();
        }
    }
}
