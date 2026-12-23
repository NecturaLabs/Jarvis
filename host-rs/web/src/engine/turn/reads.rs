//! What a request makes of the engine's lines and the model's answers, and what the chat keeps of it.

use std::{
    collections::{BTreeSet, HashSet},
    sync::Arc,
    time::Duration,
};

use jarvis_program::log::{Event as Log, Level};
use jarvis_secrets::{is_plain_name, typed::untyped};
use jarvis_system::until::Until;
use serde_json::{Map, Value, json};

use super::{
    super::{
        calls::{Calls, Told},
        chat,
        filter::is_nothing,
        lines::{self, Line},
        model::completion,
        tools::Tools,
    },
    CHECKPOINT, Ends, Replied, TurnAsked, TurnEvent, Why,
    checks::Checks,
    events::{self, Events},
    heard::{self, Outside, known_as},
    kept::Kept,
    made::{self, Made},
};
use crate::{
    store::{hex, inside::Inside, usage::Spent},
    workspace::change,
};

type Object = Map<String, Value>;

pub const UNCHECKED: &str = jarvis_contracts::TEXTS
    .at("request")
    .at("unchecked")
    .words();
/// Where a picture of the user is from.
const PICTURE: &str = "picture";
/// The engine's own tools that do nothing a page or the log shows.
const OWN: [&str; 3] = ["no_action", "todo_write", "use_tools"];
/// What runs beside the workspace. Everything else the engine has is left out.
const HERE: [&str; 8] = [
    "calculate",
    "list_files",
    "read_file",
    "run_command",
    "search_files",
    "write_file",
    "no_action",
    "todo_write",
];
/// What the audit log keeps of an argument only as a digest, and how much it keeps of any other.
const HASHED: [&str; 3] = ["command", "content", "find"];
const LONGEST_ARGUMENT: usize = 1000;
/// All that is told of a command that worked and printed nothing.
const SILENT: &str = "exit 0";
/// What Jarvis says itself of a call.
const STATUS: &str = "tool_status";
const MEMORY: &str = "state/jarvis/memory.sqlite";
const PERSONA: &str = "state/jarvis/persona.json";

/// The words of a request that ended with none of the engine's.
fn without_reply(code: &str, error: &str) -> Result<String, Ends> {
    match lines::failed(code, error) {
        lines::Failed::Told(words) => Ok(words),
        lines::Failed::Start => {
            let words = "The engine could not read the request it was given";
            Log::new(Level::Error, "web.request.unread", words).write();
            Err(Ends::Failed(Why::Workspace))
        }
        lines::Failed::Ended(_) => Err(Ends::Failed(Why::Model)),
    }
}

/// What the checkpoint of a request keeps from one to the next, beside its calls and what it read.
struct Known {
    /// Whether it read what is the user's alone.
    is_private: bool,
    /// The words added to it that the engine took.
    steers: Value,
    /// What was done, for the notes under the reply.
    work: Object,
}

impl Known {
    /// What a request goes on with, or what a new one starts with.
    fn of(checkpoint: &Object, steers: &[String], began: i64) -> Self {
        let kept = |name: &str| checkpoint.get(name).and_then(Value::as_object);
        let mut work = object(json!({"lookups": [0, false], "asked": {}}));
        work.extend(kept("work").cloned().unwrap_or_default());
        work.insert("began".to_owned(), began.into());
        Self {
            is_private: kept("provenance")
                .is_some_and(|it| it.get("private") == Some(&true.into())),
            steers: steers.into(),
            work,
        }
    }
}

fn object(value: Value) -> Object {
    match value {
        Value::Object(fields) => fields,
        _ => Object::new(),
    }
}

/// A request while it runs, as far as it is known here.
pub struct Reads {
    pub request: String,
    pub events: Events,
    pub kept: Kept,
    pub checks: Checks,
    /// What the engine is to be told next.
    pub says: Vec<Value>,
    chat: Object,
    /// Whether the engine said how the request ended.
    is_over: bool,
    /// Whether all of its work is done.
    is_done: bool,
    /// What the request read. The chat before it counts, too.
    outside: Arc<Outside>,
    /// From where a checkpoint says that it read, or a tool of the engine told.
    seen: BTreeSet<String>,
    /// The tools beside the engine, by name.
    beside: HashSet<String>,
    made: made::Calls,
    /// What a restart needs to know beside the engine's own state.
    known: Known,
    /// How many answers the model gave to the request.
    answers: u64,
    /// The tokens written, and in how long.
    written: (f64, f64),
    /// The last reading of the context, and whether it was an estimate.
    context: Option<(Object, bool)>,
    checkpoint: Object,
    memory: Option<Object>,
}

impl Reads {
    /// `steers` were added before a restart, and the request began at the second `began`.
    pub fn new(
        asked: &TurnAsked,
        steers: &[String],
        began: i64,
        events: Events,
        kept: Kept,
        checks: Checks,
        outside: Arc<Outside>,
    ) -> Self {
        let checkpoint = asked.resume.clone().unwrap_or_default();
        let kept_of = |name: &str| checkpoint.get(name).unwrap_or(&Value::Null);
        let provenance = kept_of("provenance");
        let seen = provenance["outside"].as_array().into_iter().flatten();
        let seen = seen.filter_map(|it| Some(it.as_str()?.to_owned()));
        if !asked.pictures.is_empty() {
            outside.marked(PICTURE);
        }
        outside.restore(kept_of("heard"), &provenance["lost"]);
        let mut made = made::Calls::default();
        made.restore(kept_of("work"));
        Self {
            request: asked.request.clone(),
            events,
            kept,
            checks,
            says: Vec::new(),
            chat: Object::new(),
            is_over: false,
            is_done: false,
            seen: seen.collect(),
            beside: HashSet::new(),
            made,
            known: Known::of(&checkpoint, steers, began),
            outside,
            answers: 0,
            written: (0.0, 0.0),
            context: None,
            checkpoint,
            memory: None,
        }
    }

    pub fn is_over(&self) -> bool {
        self.is_over
    }

    /// What is left of it: where it is recorded, and what the chat keeps.
    pub fn over(self) -> (Kept, Option<Object>) {
        (self.kept, self.memory)
    }

    /// Notes what the chat before it brought, and that this engine answers it.
    pub async fn begin(&mut self, chat: &Object) -> Result<(), Ends> {
        self.chat = chat.clone();
        for mark in chat::marks(chat) {
            self.outside.marked(mark);
        }
        if self.checkpoint.is_empty() {
            self.checkpoint = self.fresh(Value::Null);
        }
        self.save().await
    }

    /// Which tools the engine has, by its `start` line.
    pub fn offers(&mut self, tools: &Value) {
        let tools = tools.as_array().into_iter().flatten();
        let beside = tools.filter(|tool| tool["runs"] == "there");
        let names = beside.filter_map(|tool| Some(tool["name"].as_str()?.to_owned()));
        self.beside = names.collect();
    }

    /// What stands beside the user's words: which pictures there are, and what the memory holds.
    pub async fn beside(&mut self, asked: &TurnAsked, tools: &Tools) -> Vec<String> {
        let mut beside = vec![attached(asked).await];
        if tools.has("memory_search") {
            let (words, profile) = (asked.words.clone(), asked.profile.clone());
            // Later than this it is of no use, and it ends by itself.
            let until = Until::after(jarvis_tools_memory::recall_limit());
            let found = tokio::task::spawn_blocking(move || {
                let kept = std::fs::read(profile.join(PERSONA)).ok();
                let kept = kept.and_then(|it| serde_json::from_slice::<Value>(&it).ok());
                let language = kept.map_or(Value::Null, |it| it["language"].clone());
                jarvis_tools_memory::call(
                    "memory_recall",
                    json!({"args": {"words": words, "outside": false, "until": until}, "whose": "account"}),
                    json!({
                        "file": profile.join(MEMORY),
                        "language": language.as_str().unwrap_or_default(),
                    }),
                    &jarvis_system::scope::Stop::default(),
                )
            });
            let found = found.await.ok().flatten().unwrap_or_default();
            if let Some(text) = found["done"]["text"].as_str().filter(|it| !it.is_empty()) {
                beside.push(text.to_owned());
                self.kept.recalled(&found["done"]["ids"]).await;
            }
        }
        beside
    }

    /// Answers a line. The reply, if it ends the request. `is_stopping`: only the last words count.
    pub async fn line(
        &mut self,
        line: &[u8],
        calls: &Arc<Calls>,
        is_stopping: bool,
    ) -> Result<Option<Replied>, Ends> {
        let read = lines::read(line, &self.request, is_stopping);
        let read = read.map_err(|_| self.not_the_engine())?;
        let Some(read) = read else {
            return Ok(None);
        };
        match read {
            Line::ModelCall {
                id,
                body,
                timeout_ms,
            } => {
                let patience = match timeout_ms {
                    0 => Duration::MAX,
                    limit => Duration::from_millis(limit),
                };
                let asked = calls.ask(&id, body.into(), patience);
                asked.map_err(|_| self.not_the_engine())?;
            }
            Line::ToolCall(call) => {
                let no = super::super::tools::failed(UNCHECKED, false, "blocked");
                self.say("tool_result", json!({"id": call.id, "result": no}));
            }
            Line::Check { id, name, args } => {
                let asked = self.checks.begin(id, name, args);
                asked.map_err(|_| self.not_the_engine())?;
            }
            Line::ReadResults { id } => self.say("pages", json!({"id": id, "pages": []})),
            Line::Approve { id, hash, .. } => {
                self.say(
                    "approval",
                    json!({"id": id, "hash": hash, "answer": "deny"}),
                );
            }
            Line::Cancel { id } => calls.cancel(&id),
            Line::Steered { .. } => self.events.tell(TurnEvent::Steered(0)).await?,
            Line::Event { event } => self.event(&event).await?,
            Line::Audit { event } => self.kept.decided(&event).await,
            Line::Checkpoint { state, id } => {
                self.checkpoint = self.fresh(state.into());
                self.save().await?;
                if let Some(id) = id {
                    self.say("saved", json!({"id": id})); // An action waits for this.
                }
            }
            Line::Alive {} => {}
            Line::Finish(finish) => return self.finish(*finish).await.map(Some),
        }
        Ok(None)
    }

    fn not_the_engine(&self) -> Ends {
        let words = "The engine of a web request gave up";
        Log::new(Level::Error, "web.request.gave_up", words).write();
        Ends::Failed(Why::Workspace)
    }

    /// Tells the engine whether an edit or a command may begin.
    pub fn checked(&mut self, question: &str, answer: Value) {
        let mut fields = object(answer);
        fields.insert("id".to_owned(), question.into());
        self.say("checked", fields.into());
    }

    fn say(&mut self, kind: &str, fields: Value) {
        let mut line = json!({"type": kind, "request": self.request});
        if let (Some(line), Value::Object(fields)) = (line.as_object_mut(), fields) {
            line.extend(fields);
        }
        self.says.push(line);
    }

    /// Takes what came of a call to the model. What the engine is told of it.
    pub async fn answered(&mut self, told: Told) -> Result<Option<Value>, Ends> {
        let (id, said, is_the_reply, took) = match told {
            Told::Spent(spent) => {
                self.events.tell(TurnEvent::Spent(spent)).await?;
                return Ok(None);
            }
            Told::Answered {
                id,
                said,
                is_the_reply,
                took,
            } => (id, said, is_the_reply, took),
        };
        let mut line = match &said {
            Ok(answer) => json!({"type": "model_result", "response": completion(answer)}),
            Err(why) => {
                let mut line = why.told();
                line["type"] = "model_error".into();
                line
            }
        };
        line["request"] = self.request.as_str().into();
        line["id"] = id.into();
        if let Ok(answer) = said {
            let spent = Spent::read(&answer["usage"]);
            self.events.tell(TurnEvent::Spent(spent)).await?;
            if is_the_reply {
                self.answer(&answer, took).await?;
            }
        }
        Ok(Some(line))
    }

    async fn answer(&mut self, answer: &Value, took: Duration) -> Result<(), Ends> {
        self.answers += 1;
        self.kept.answered(answer.clone(), self.answers, took).await;
        let timings = &answer["timings"];
        let made = timings["predicted_n"].as_i64();
        let ms = timings["predicted_ms"].as_f64().filter(|ms| *ms > 0.0);
        if let (Some(made), Some(ms)) = (made, ms) {
            #[expect(clippy::cast_precision_loss, reason = "no answer is that long")]
            let made = made as f64;
            self.written = (self.written.0 + made, self.written.1 + ms);
        }
        if let Some(thought) = answer["reasoning_content"].as_str() {
            self.events.thought(thought, took).await?;
        }
        self.made.answered(answer);
        Ok(())
    }

    pub async fn progress(
        &mut self,
        written: Option<super::super::calls::Written>,
    ) -> Result<(), Ends> {
        Ok(self.events.progress(written, self.answers + 1).await?)
    }

    async fn event(&mut self, event: &Object) -> Result<(), Ends> {
        let is = |name: &str, value: &str| event.get(name).is_some_and(|it| it == value);
        let key = event.get("id").and_then(Value::as_str).unwrap_or_default();
        match event.get("type").and_then(Value::as_str) {
            Some("call") => self.starts(key).await?,
            Some("result") => self.ends(key, event).await?,
            Some("context") => {
                let is_estimate = self.answers == 0;
                self.context = Some((event.clone(), is_estimate));
                self.events.context(event, is_estimate).await?;
            }
            Some("plan") => self.events.todos(event).await?,
            Some("progress") if is("phase", "compacting") => self.events.compacting().await?,
            Some("compacted") => self.events.compacted(event).await?,
            _ => {}
        }
        Ok(())
    }

    /// A call begins. One that the model did not make is none.
    async fn starts(&mut self, key: &str) -> Result<(), Ends> {
        let Some(Made { name, mut args }) = self.made.starts(key) else {
            return Ok(());
        };
        if OWN.contains(&&*name) {
            return Ok(());
        }
        let op = known_as(&name);
        untyped(&name, &mut args);
        if !self.beside.contains(&name) {
            // Those beside record their own calls, once checked.
            let is_made_up = !HERE.contains(&&*name);
            self.kept
                .called(op, audited(&args, is_made_up), is_made_up)
                .await;
        }
        self.made.runs(key, op);
        Ok(self.events.called(key, op, &args).await?)
    }

    /// A call has ended, or never began. It counts once, however often that is told. What it printed is outside text if it is of a file or a program.
    async fn ends(&mut self, key: &str, event: &Object) -> Result<(), Ends> {
        let Some(made) = self.made.ends(key) else {
            return Ok(());
        };
        let Made { name, args } = &made;
        if OWN.contains(&&**name) {
            return Ok(());
        }
        self.starts(key).await?;
        let words = |name: &str| event.get(name).and_then(Value::as_str).unwrap_or_default();
        let (text, ok) = (words("text"), words("outcome") == "ok");
        // The text may be cut, so nothing longer than this is known to hold no outside text.
        let is_silent = name == "run_command" && ok && text == SILENT;
        let origin = heard::origin(name);
        if let Some(origin) = origin.filter(|_| !is_silent) {
            self.known.is_private = true;
            self.seen.insert(origin.to_owned());
            self.outside.saw(if ok {
                heard::printed(name, args, origin, text)
            } else {
                heard::plain(origin, text)
            });
        }
        self.made.ended(key, &made, event);
        self.events.returned(key, known_as(name), event).await?;
        let origin = origin.unwrap_or(STATUS);
        self.kept.result(key, name, text, ok, origin).await;
        Ok(())
    }

    fn fresh(&self, state: Value) -> Object {
        let fresh = json!({
            "version": CHECKPOINT,
            "run": self.request,
            "state": state,
            "finished": {},
        });
        fresh.as_object().cloned().unwrap_or_default()
    }

    /// Has the caller keep from where a restart goes on.
    async fn save(&mut self) -> Result<(), Ends> {
        let known = &self.known;
        let mut provenance = json!({"outside": self.origins(), "private": known.is_private});
        let lost = self.outside.lost();
        if !lost.is_empty() {
            provenance["lost"] = json!(lost);
        }
        let mut work = known.work.clone();
        work.extend(self.made.kept());
        for (name, value) in [
            ("steers", known.steers.clone()),
            ("provenance", provenance),
            ("work", work.into()),
            ("heard", self.outside.rows()),
        ] {
            self.checkpoint.insert(name.to_owned(), value);
        }
        Ok(self.events.keep(self.checkpoint.clone()).await?)
    }

    /// All places from which the text came that the request read.
    fn origins(&self) -> BTreeSet<String> {
        &self.seen | &self.outside.origins()
    }

    /// Whether the engine saw nothing of the work asked for fail, stay open or end unknown.
    async fn is_complete(&self, proof: &Object) -> bool {
        let is_set = |name: &str| proof.get(name).is_some_and(|it| !is_nothing(it));
        if is_set("uncertain") || is_set("open_tasks") {
            return false;
        }
        let failed = proof.get("failed").and_then(Value::as_array);
        for action in failed.into_iter().flatten().filter_map(Value::as_object) {
            if !self.checks.allowed().is_beyond_a_site(action).await {
                return false;
            }
        }
        true
    }

    /// Ends what still runs for the request, once its engine has ended.
    pub async fn close(&mut self) {
        self.checks.end(self.is_done).await;
        for (key, op) in self.made.lost() {
            self.kept.lost(&op, &key).await;
        }
    }

    async fn finish(&mut self, finish: lines::Finish) -> Result<Replied, Ends> {
        self.is_over = true;
        let changed = finish.proof.get("changed"); // Before a restart, too.
        self.made.receipts.wrote |= changed.is_some_and(|it| !is_nothing(it));
        let memory = self.remembered(&finish.turn);
        let is_stopped = finish.outcome == "stopped" || finish.code == "revoked";
        if is_stopped || ["invalid_start", "ended"].contains(&&*finish.code) {
            let how = if is_stopped { "stopped" } else { "failed" };
            self.memory = memory.map(|turn| lines::cut_short(turn, &finish.receipts, how));
            if is_stopped {
                return Err(Ends::Stopped);
            }
        } else {
            self.memory = memory;
        }
        let is_completed = finish.outcome == "completed";
        let text = if is_completed {
            finish.reply
        } else {
            without_reply(&finish.code, &finish.error)?
        };
        let turns = self.chat.get("turns").and_then(Value::as_array);
        let turns = turns.map_or(0, Vec::len) + 1;
        let context = self.context.as_ref();
        let context = context.map(|(event, is_estimate)| (event, *is_estimate, turns));
        let (made, ms) = self.written;
        let mut stats = events::stats(made, ms / 1000.0, context);
        self.is_done = is_completed && self.is_complete(&finish.proof).await;
        let shown = &self.events.shown;
        let text = self.made.receipts.told(shown, &text, &[], false);
        let text = text.map_err(|error| super::workspace(&error))?;
        let outcomes = self.made.outcomes();
        if !outcomes.is_empty() {
            stats.insert("outcomes".to_owned(), outcomes.into());
        }
        if let Some(intent) = events::intent(&self.checks.allowed().intent().await) {
            stats.insert("intent".to_owned(), intent.into());
        }
        Ok(Replied {
            text,
            memory: None,
            summary: chat::kept_summary(&finish.chat, &self.chat)
                .and_then(|summary| chat::clean_summary(&summary.into())),
            stats,
        })
    }

    /// What the chat keeps of the turn, never without where its text came from.
    fn remembered(&self, told: &Value) -> Option<Object> {
        let memory = chat::kept_turn(told);
        let marks = chat::outside(memory.as_ref(), &self.origins(), self.known.is_private);
        let is_outside = marks.get("outside").is_some_and(|it| it != "");
        let Some(mut memory) = memory else {
            return is_outside.then_some(marks);
        };
        memory.extend(marks.clone());
        if !is_outside {
            return Some(memory);
        }
        memory.remove("thought"); // It may repeat outside text as Jarvis's own.
        // What cannot be kept must not take its marks along.
        Some(if chat::fits(&memory) { memory } else { marks })
    }
}

/// The arguments of a call as the audit log keeps them. Of a call to a tool nobody has all of them are
/// digests, and only plain names are kept: the model may have hidden something in them.
fn audited(args: &Object, is_made_up: bool) -> Object {
    let args = args
        .iter()
        .filter(|(name, _)| !is_made_up || is_plain_name(name));
    let args = args.map(|(name, value)| {
        let kept = if is_made_up || HASHED.contains(&&**name) {
            jarvis_gate::digested(value)
        } else if let Value::String(words) = value {
            words
                .chars()
                .take(LONGEST_ARGUMENT)
                .collect::<String>()
                .into()
        } else {
            value.clone()
        };
        (name.clone(), kept)
    });
    args.collect()
}

/// Puts the pictures of a request into the workspace, and says where they are.
async fn attached(asked: &TurnAsked) -> String {
    if asked.pictures.is_empty() {
        return String::new();
    }
    let pictures = asked.pictures.clone();
    let workspace = asked.workspace.clone();
    let names = tokio::task::spawn_blocking(move || {
        let root = Inside::root(&workspace).ok();
        let names = pictures.iter().map(|picture| {
            let ending = if picture.mime == "image/png" {
                "png"
            } else {
                "jpg"
            };
            let name = format!("attachments/{}.{ending}", own_name());
            let made = root
                .as_ref()
                .map(|root| change::create(root, &name, &picture.data, false));
            if made.is_some_and(|made| made.is_ok()) {
                name
            } else {
                "unavailable".to_owned()
            }
        });
        names.collect::<Vec<_>>().join(", ")
    });
    let names = names.await.unwrap_or_default();
    format!("\nAttached files in message order: {names}.")
}

fn own_name() -> String {
    let mut bytes = [0; 16];
    // An error leaves zeros: the file is then there already, and is not written over.
    let _ = aws_lc_rs::rand::fill(&mut bytes);
    hex(&bytes)
}
