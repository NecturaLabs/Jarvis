//! What a request makes of the engine's lines and the model's answers, and what the chat keeps of it.

use std::{
    collections::BTreeSet,
    io::{self, Read as _},
    path::Path,
    sync::Arc,
    time::Duration,
};

use jarvis_engine::agent::news_of;
use jarvis_gate::{Heard, web::allow::is_misplaced};
use jarvis_program::{
    log::{Event as Log, Level, as_code},
    pyjson::dumps,
};
use jarvis_secrets::{
    is_plain_name,
    typed::{typed, untyped},
};
use jarvis_system::until::Until;
use rustix::fs::OFlags;
use serde_json::{Map, Value, json};
use tokio::sync::watch;

use super::{
    super::{
        calls::{Calls, Told},
        chat,
        filter::{Refusal, is_nothing},
        lines::{self, Line},
        model::completion,
        rooms::{Showing, Task},
        told,
        tools::{NoTools, Said},
        transcript,
    },
    CHECKPOINT, Ends, Replied, TurnAsked, TurnEvent, Why,
    beside::{Beside, Ended, Now},
    checks::Checks,
    download::Done,
    events::{self, Events},
    heard::{self, Outside, WEB, known_as},
    kept::Kept,
    links::Links,
    made::{self, Made, SITES},
    resumed, texts,
    videos::Watched,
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
const HERE: [&str; 10] = [
    "calculate",
    "list_files",
    "read_file",
    "run_command",
    "command_output",
    "stop_command",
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
/// The tool that makes a site ready, and what the user reads when nobody can say that it is done.
const INCOMPLETE: &str = jarvis_contracts::TEXTS
    .at("site_check")
    .at("incomplete")
    .words();
/// The longest change to a site.
const LONGEST_CHANGE: usize = 4096;
/// Bytes of a settings file of a profile.
const MOST_SMALL: u64 = 1 << 20;
/// Calls and checks of an engine that may use as many as it likes.
const MOST_CALLS: u64 = 1_000_000;
/// Those it may make beyond twice its budget, which it keeps itself.
const MARGIN: u64 = 100;
/// The tools whose work leaves nothing behind that a note would tell of.
const TRANSIENT: [&str; 5] = jarvis_contracts::CHOICES.at("web_transient").list();
/// What Jarvis says itself of a call.
const STATUS: &str = "tool_status";
const MEMORY: &str = "state/jarvis/memory.sqlite";
const STATE: &str = "state/jarvis";
const PERSONA: &str = "persona.json";

/// What the engine of `request` is told of a call to the model.
pub fn model_said(
    request: &str,
    id: String,
    said: &Result<Value, crate::engine::model::Failed>,
) -> Value {
    let mut line = match said {
        Ok(answer) => json!({"type": "model_result", "response": completion(answer)}),
        Err(why) => {
            let mut line = why.told();
            line["type"] = "model_error".into();
            line
        }
    };
    line["request"] = request.into();
    line["id"] = id.into();
    line
}

/// The words of a request that ended with none of the engine's.
fn without_reply(code: &str, error: &str) -> Result<String, Ends> {
    match lines::failed(code, error) {
        lines::Failed::Told(words) => Ok(words),
        lines::Failed::Start => {
            let words = "The engine could not read the request it was given";
            // Its first words name a field or a tool, and nothing that was asked.
            Log::new(Level::Error, "web.request.unread", words)
                .error(as_code(error))
                .write();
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
    steers: Vec<String>,
    /// What stands beside the user's words. The engine is given it again after a restart.
    beside: Vec<String>,
    /// What was done, for the notes under the reply.
    work: Object,
}

impl Known {
    /// What a request goes on with, or what a new one starts with.
    fn of(checkpoint: &Object, steers: &[String], began: i64) -> Self {
        let kept = |name: &str| checkpoint.get(name).and_then(Value::as_object);
        let mut work = kept("work").cloned().unwrap_or_default();
        work.insert("began".to_owned(), began.into());
        Self {
            is_private: kept("provenance")
                .is_some_and(|it| it.get("private") == Some(&true.into())),
            steers: steers.to_vec(),
            beside: checkpoint.get("beside").map(texts).unwrap_or_default(),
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

/// What a request needs to be read with.
pub struct With {
    pub events: Events,
    pub kept: Kept,
    pub checks: Checks,
    pub outside: Arc<Outside>,
    pub beside: Beside,
    pub videos: Watched,
    /// Where it is noted what goes on beside the chat.
    pub beside_it: Showing,
    /// The tool calls that the engine may make.
    pub calls: Option<u64>,
    pub stop: watch::Receiver<bool>,
}

/// A request that the engine says is over, before the tools beside it have.
pub struct Finished {
    replied: Replied,
    /// The tools are to say what becomes of a site.
    site: bool,
    /// A site was made ready.
    is_staged: bool,
}

/// The summary in the engine's `chat`, if one was made of the chat that it was `sent`. The engine counts the
/// exchanges it was given, the chat all it has: a summary covered `folded` of them before.
pub fn summed(chat: &Value, sent: &Object, folded: u64) -> Option<Object> {
    let mut summary = chat::kept_summary(chat, sent)?;
    let covered = summary.get("folded").and_then(Value::as_u64)?;
    summary.insert("folded".to_owned(), (folded + covered).into());
    chat::clean_summary(&summary.into())
}

/// What is left of a request.
pub struct Over {
    /// Where it is recorded.
    pub kept: Kept,
    /// What the chat keeps of one without a reply.
    pub memory: Option<Object>,
    pub summary: Option<Object>,
    pub known: Option<Object>,
    pub links: Links,
}

fn incomplete() -> String {
    format!("\n\n{INCOMPLETE}")
}

/// A request while it runs, as far as it is known here.
pub struct Reads {
    pub request: String,
    pub events: Events,
    pub kept: Kept,
    pub checks: Checks,
    /// What the engine is to be told next.
    pub says: Vec<Value>,
    /// The words that were added since it began, and how many of them it took.
    added: Vec<String>,
    taken: usize,
    /// The chat as the engine was given it, and how many exchanges before it a summary covers.
    chat: Object,
    folded: u64,
    /// The commands that go on beside the chat, as far as the engine told.
    pub runs: Vec<Task>,
    /// What was built is refused, and all commands are to end.
    pub is_refused: bool,
    /// What they told too late for the request.
    pub news: Vec<String>,
    pub beside_it: Showing,
    /// Whether the engine said how the request ended.
    is_over: bool,
    /// The request was stopped: nothing begins any more.
    is_stopping: bool,
    stop: watch::Receiver<bool>,
    /// Whether all of its work is done.
    is_done: bool,
    /// What the request read. The chat before it counts, too.
    outside: Arc<Outside>,
    /// From where a checkpoint says that it read, or a tool of the engine told.
    seen: BTreeSet<String>,
    pub beside: Beside,
    pub videos: Watched,
    links: Links,
    made: made::Calls,
    /// A change of a site was begun before a restart: this request makes and tells of none.
    has_changed_a_site: bool,
    /// What a restart needs to know beside the engine's own state.
    known: Known,
    /// How many calls and checks it asked for, and how many no engine goes beyond.
    calls: u64,
    most_calls: u64,
    /// How many answers the model gave to the request.
    answers: u64,
    /// The tokens written, and in how long.
    written: (f64, f64),
    /// The last reading of the context, and whether it was an estimate.
    context: Option<(Object, bool)>,
    checkpoint: Object,
    memory: Option<Object>,
    /// The summary of the chat that the request made.
    summary: Option<Object>,
    /// What else the chat keeps for the engine.
    keeps: Option<Object>,
}

impl Reads {
    /// `steers` were added before a restart, and the request began at the second `began`.
    pub fn new(asked: &TurnAsked, steers: &[String], began: i64, with: With) -> Self {
        let With {
            events,
            kept,
            checks,
            outside,
            mut beside,
            videos,
            calls,
            beside_it,
            stop,
        } = with;
        let checkpoint = asked.resume.clone().unwrap_or_default();
        let kept_of = |name: &str| checkpoint.get(name).unwrap_or(&Value::Null);
        let provenance = kept_of("provenance");
        if !asked.pictures.is_empty() {
            outside.marked(PICTURE);
        }
        outside.restore(&provenance["lost"]);
        let mut made = made::Calls::default();
        let work = kept_of("work");
        made.restore(work);
        let names = work["asked"].as_object().into_iter().flatten();
        beside.asked.extend(names.map(|(name, _)| name.clone()));
        let rows = kept_of("heard").as_array().cloned();
        let mut reads = Self {
            request: asked.request.clone(),
            events,
            kept,
            checks,
            says: Vec::new(),
            added: Vec::new(),
            taken: 0,
            chat: Object::new(),
            folded: 0,
            runs: Vec::new(),
            is_refused: false,
            news: Vec::new(),
            beside_it,
            is_over: false,
            is_stopping: false,
            stop,
            is_done: false,
            seen: texts(&provenance["outside"]).into_iter().collect(),
            beside,
            videos,
            links: Links::new(&asked.web_state),
            made,
            has_changed_a_site: asked.has_changed_a_site,
            known: Known::of(&checkpoint, steers, began),
            outside,
            calls: 0,
            most_calls: calls.unwrap_or(MOST_CALLS) * 2 + MARGIN,
            answers: 0,
            written: (0.0, 0.0),
            context: None,
            checkpoint,
            memory: None,
            summary: None,
            keeps: None,
        };
        // The texts stand in their order. Of the web's text that is not among them nobody knows when it came.
        let texts = || rows.iter().flatten();
        let is_unplaced = reads.seen.contains(WEB) && texts().all(|row| row["origin"] != WEB);
        for row in texts() {
            let has_web = is_unplaced || reads.outside.origins().contains(WEB);
            reads.saw_after(heard::again(row), has_web);
        }
        reads
    }

    /// Takes in what the request read from outside, for the checks here and those of the tools.
    fn saw(&mut self, heard: Heard) {
        let has_web = self.outside.origins().contains(WEB) || self.seen.contains(WEB);
        self.saw_after(heard, has_web);
    }

    /// Takes in what commands beside the chat have to tell. None of it is the user's.
    pub fn hears_news(&mut self, news: &[String]) {
        for text in news {
            self.saw(heard::plain(heard::SHELL, text));
        }
    }

    /// The same, where it is known whether text of the web was there before it.
    fn saw_after(&mut self, heard: Heard, has_web: bool) {
        if heard::origin_gives_addresses(&heard.origin) {
            self.links.read(&heard.text, has_web);
        }
        if let Some(row) = self.outside.saw(heard) {
            self.beside.hears(row);
        }
    }

    pub fn is_over(&self) -> bool {
        self.is_over
    }

    pub fn over(self) -> Over {
        let summary = if self.is_over {
            self.summary
        } else {
            // The engine had no time to tell. A checkpoint does not hold the tasks and files.
            let mut chat = self.checkpoint["state"]["chat"].clone();
            for name in ["plan", "touched"] {
                if let (Some(chat), Some(kept)) = (chat.as_object_mut(), self.chat.get(name)) {
                    chat.insert(name.to_owned(), kept.clone());
                }
            }
            self.summed(&json!({"data": chat}))
        };
        Over {
            kept: self.kept,
            memory: self.memory,
            summary,
            known: self.keeps,
            links: self.links,
        }
    }

    /// The summary in the engine's `chat`, if the request made one.
    fn summed(&self, chat: &Value) -> Option<Object> {
        summed(chat, &self.chat, self.folded)
    }

    /// Notes what the chat before it brought, and that this engine answers it. The summary of the chat
    /// covers `folded` exchanges.
    pub async fn begin(&mut self, chat: &Object, folded: u64) -> Result<(), Ends> {
        self.chat = chat.clone();
        self.folded = folded;
        for mark in chat::marks(chat) {
            self.outside.marked(mark);
        }
        if self.checkpoint.is_empty() {
            self.checkpoint = self.fresh(Value::Null);
        }
        self.save().await
    }

    /// What stands beside the user's words: which pictures there are, whether the chat's site went offline, and
    /// what the memory holds.
    pub async fn stands_beside(&mut self, asked: &TurnAsked) -> Vec<String> {
        let mut beside = vec![attached(asked).await, asked.offline.clone()];
        // What a command printed asks for nothing that the memory holds.
        if self.beside.tools.has("memory_search") && news_of(&asked.words).is_none() {
            let (words, profile) = (asked.words.clone(), asked.profile.clone());
            // Later than this it is of no use, and it ends by itself.
            let until = Until::after(jarvis_tools_memory::recall_limit());
            let found = tokio::task::spawn_blocking(move || {
                let kept = small(&profile, STATE, PERSONA).ok();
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
        beside.retain(|text| !text.is_empty());
        self.known.beside.clone_from(&beside);
        beside
    }

    /// The same of a request that goes on after a restart.
    pub fn stood_beside(&self) -> Vec<String> {
        self.known.beside.clone()
    }

    /// Answers a line. The reply, if it ends the request. `is_stopping`: only the last words count.
    pub async fn line(
        &mut self,
        line: &[u8],
        calls: &Arc<Calls>,
        is_stopping: bool,
    ) -> Result<Option<Finished>, Ends> {
        self.is_stopping |= is_stopping;
        let read = lines::read(line, &self.request, is_stopping);
        let read = read.map_err(|_| self.not_the_engine())?;
        let Some(read) = read else {
            return Ok(None);
        };
        if matches!(read, Line::ToolCall(_) | Line::Check { .. }) {
            self.calls += 1;
            if self.calls > self.most_calls + self.beside.lookups.more_calls() {
                return Err(self.not_the_engine()); // Each may leave a line in the audit log.
            }
        }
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
                self.beside.call(call).map_err(|_| self.not_the_engine())?;
                self.goes_on().await?;
            }
            Line::Check { id, name, args } => {
                let asked = self.checks.begin(id, name, args);
                asked.map_err(|_| self.not_the_engine())?;
            }
            Line::ReadResults { id } => self.say("pages", json!({"id": id, "pages": []})),
            Line::Approve { id, hash, action } => {
                // What may run was decided when it was offered, and the tool checks each call itself.
                // The engine's own edits and commands ask otherwise (`Check`).
                let op = action.get("op").and_then(Value::as_str).unwrap_or_default();
                let is_remote = action.get("kind").is_some_and(|kind| kind == "remote");
                let is_ours = is_remote && self.beside.tools.has(op);
                let answer = if is_ours { "once" } else { "deny" };
                self.say(
                    "approval",
                    json!({"id": id, "hash": hash, "answer": answer}),
                );
            }
            Line::Cancel { id } => {
                calls.cancel(&id);
                self.with_now(async |beside, now| beside.cancel(&id, now).await)
                    .await?;
                self.goes_on().await?;
            }
            Line::Steered { ids } => self.takes(ids.len()).await?,
            Line::Event { mut event } => {
                if let Some(Value::String(text)) = event.get_mut("text") {
                    transcript::shorten(text); // No tool prints so much, and all of it is searched.
                }
                self.event(&event).await?;
            }
            Line::Audit { event } => self.kept.decided(&event).await,
            Line::Checkpoint { state, id } => {
                self.checkpoint = self.fresh(state.into());
                self.save().await?;
                if let Some(id) = id {
                    self.say("saved", json!({"id": id})); // An action waits for this.
                }
            }
            Line::Alive {} => {}
            Line::Tasks { tasks, news } => {
                self.beside_it.shows(&tasks);
                self.runs = tasks;
                if self.is_refused {
                    self.ends_commands(); // One went on beside the chat only now.
                }
                if !news.is_empty() {
                    let line = json!({"type": "untold", "news": news});
                    self.says.push(line); // It came as this request began, which takes it in now.
                }
            }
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

    /// Ends the work: what was built is refused. What still asks to begin is told so.
    pub fn refuses(&mut self) {
        self.is_refused = true;
        self.checks.shut();
        self.ends_commands();
    }

    fn ends_commands(&mut self) {
        let ends = |task: &Task| json!({"type": "stop_task", "id": task.id});
        self.says.extend(self.runs.iter().map(ends));
    }

    fn say(&mut self, kind: &str, fields: Value) {
        let mut line = json!({"type": kind, "request": self.request});
        if let (Some(line), Value::Object(fields)) = (line.as_object_mut(), fields) {
            line.extend(fields);
        }
        self.says.push(line);
    }

    /// Has the engine told of words that the user added.
    pub fn adds(&mut self, words: String) {
        let count = (self.added.len() + 1).to_string();
        self.say("steer", json!({"id": count, "text": words}));
        self.added.push(words);
    }

    /// The engine took so many more of the words that were added. Now they are the user's for all that
    /// is decided here.
    async fn takes(&mut self, count: usize) -> Result<(), Ends> {
        let fresh: Vec<_> = self.added[self.taken..]
            .iter()
            .take(count)
            .cloned()
            .collect();
        if fresh.is_empty() {
            return Ok(());
        }
        self.taken += fresh.len();
        self.beside.lookups.renewed();
        // Whoever judges anew from now on has them.
        self.outside.added(&fresh);
        self.checks.added(&fresh);
        for words in fresh {
            self.beside.tools.added(&words);
            self.links.gave(&words);
            self.kept.added(&words).await;
            self.known.steers.push(words);
        }
        self.events.tell(TurnEvent::Steered(self.taken)).await?;
        self.save().await // The engine's own checkpoint holds them already.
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
        let line = model_said(&self.request, id, &said);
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

    /// Does something with the calls beside the engine, by what the request is now.
    async fn with_now(
        &mut self,
        does: impl AsyncFnOnce(&mut Beside, &Now<'_>) -> Result<(), NoTools>,
    ) -> Result<(), Ends> {
        let made = &self.made;
        let now = Now {
            listed: &self.links.listed(),
            numbered: &|number| self.links.numbered(number),
            whole: &|path| made.read_at(path),
            marks: self.outside.marks(),
            is_stopped: self.is_stopping || *self.stop.borrow(),
        };
        let done = does(&mut self.beside, &now).await;
        done.map_err(|_| Ends::Failed(Why::Workspace))
    }

    /// Begins the calls beside the engine that may, and tells it of those that ended here.
    async fn goes_on(&mut self) -> Result<(), Ends> {
        self.with_now(async |beside, now| beside.starts(now).await)
            .await?;
        while let Some(ended) = self.beside.next_ended() {
            self.tool_ended(ended).await?;
            self.with_now(async |beside, now| beside.starts(now).await)
                .await?;
        }
        Ok(())
    }

    /// Takes what was said of a call that is about to send something to the web.
    pub async fn judged(&mut self, number: &str, refused: Option<Refusal>) -> Result<(), Ends> {
        self.with_now(async |beside, now| beside.judged(number, refused, now).await)
            .await?;
        self.goes_on().await
    }

    /// Takes what the tools beside the engine say. Their word on all of their work, if it is that.
    pub async fn tools_said(&mut self, said: Said) -> Result<Option<Option<Object>>, Ends> {
        match said {
            Said::Ended {
                question,
                call,
                result,
            } => {
                let ended = Ended {
                    question,
                    call,
                    result,
                };
                self.tool_ended(ended).await?;
                self.goes_on().await?;
            }
            Said::Relayed(relayed) => {
                let line = &relayed.line;
                // They may say nothing else to the page or to this server.
                if let Some(picture) = line.get("shown_image") {
                    self.events.picture(picture, line.get("caption")).await?;
                } else if let Some(call) = line.get("watch") {
                    let asked = self.videos.ask(call.clone());
                    asked.map_err(|_| Ends::Failed(Why::Workspace))?;
                }
            }
            Said::Finished(said) => return Ok(Some(said)),
        }
        Ok(None)
    }

    /// Takes a download that is over.
    pub async fn fetched(&mut self, done: Done) -> Result<(), Ends> {
        let ended = self.beside.fetched(done);
        self.tool_ended(ended).await?;
        self.goes_on().await
    }

    async fn tool_ended(&mut self, ended: Ended) -> Result<(), Ends> {
        let Ended {
            question,
            call,
            mut result,
        } = ended;
        self.events.is_done(&call);
        if let Some(state) = result.remove("web_state").filter(|it| !it.is_null()) {
            self.links.told(state.as_str().unwrap_or_default());
        }
        result.remove("more"); // Only this server grants it.
        let how = result.remove("typed");
        let made = self.made.get(&call);
        if let (Some(made), Some("password" | "words")) =
            (made, how.as_ref().and_then(Value::as_str))
        {
            typed(&made.name, &made.args, how == Some("password".into()));
        }
        let name = self.beside.over(&question);
        let is_kept = self.beside.tools.acts(&name) && !TRANSIENT.contains(&&*name);
        self.beside.is_unsure |= is_kept && result.get("uncertain") == Some(&true.into());
        let origin = heard::place(&result);
        // One beside it in the same answer may be of another tool.
        let args = made.filter(|made| made.name == name).map(|made| &made.args);
        let is_ok = result.get("ok") == Some(&true.into());
        let more = if origin == Some(WEB) && is_ok && !self.beside.tools.acts(&name) {
            self.beside.lookups.ended(args)
        } else {
            None
        };
        if let Some(origin) = origin {
            self.made.came(&call, origin);
            self.seen.insert(origin.to_owned());
            self.known.is_private |= chat::PRIVATE.contains(&origin);
            // What only this text names is no wish of the user's, for a command's hosts either.
            let text = result.get("text").and_then(Value::as_str);
            self.saw(heard::plain(origin, text.unwrap_or_default()));
        }
        if let Some(more) = more {
            let deep = self.beside.lookups.deep();
            self.kept.deepened(deep, &more["seconds"]).await;
            result.insert("more".to_owned(), more);
        }
        if !call.is_empty()
            && let Some(finished) = self.checkpoint.get_mut("finished")
        {
            finished[call] = result.clone().into(); // A restart from now on finds it.
        }
        self.save().await?;
        self.say("tool_result", json!({"id": question, "result": result}));
        Ok(())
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
        if !self.beside.tools.has(&name) {
            // Those beside record their own calls, once checked.
            let is_made_up = !HERE.contains(&&*name);
            self.kept
                .called(op, audited(&args, is_made_up), is_made_up)
                .await;
        }
        self.made.runs(key, op);
        Ok(self.events.called(key, op, &args).await?)
    }

    /// A call has ended, or never began. It counts once, however often that is told. What it printed is
    /// outside text if it is of a file or a program.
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
            self.saw(if ok {
                heard::printed(name, args, origin, text)
            } else {
                heard::plain(origin, text)
            });
        }
        // A project's notes may be anybody's, so what they name is not named by the user: no command sends
        // anything there on their account.
        let notes = words("project_notes");
        if !notes.is_empty() {
            self.seen.insert(WEB.to_owned());
            self.saw(heard::plain(WEB, notes));
        }
        self.made.ended(key, &made, event);
        self.events.returned(key, known_as(name), event).await?;
        let came_from = self.made.came_from(key);
        let origin = origin.or(came_from).unwrap_or(STATUS);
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
        work.insert("lookups".to_owned(), self.beside.lookups.kept());
        let asked = self.beside.asked.iter();
        let asked: Object = asked.map(|name| (name.clone(), true.into())).collect();
        work.insert("asked".to_owned(), asked.into());
        for (name, value) in [
            ("steers", known.steers.clone().into()),
            ("beside", known.beside.clone().into()),
            ("provenance", provenance),
            ("work", work.into()),
            ("heard", self.outside.rows()),
        ] {
            self.checkpoint.insert(name.to_owned(), value);
        }
        if !resumed::fits(&self.checkpoint) {
            return Err(self.not_the_engine()); // No restart could go on from it.
        }
        Ok(self.events.keep(self.checkpoint.clone()).await?)
    }

    /// All places from which the text came that the request read.
    fn origins(&self) -> BTreeSet<String> {
        &self.seen | &self.outside.origins()
    }

    /// Whether the engine saw nothing of the work asked for fail, stay open or end unknown. Once the change of
    /// a site is ready, what Sites refused before it is settled: a request makes one change.
    fn is_complete(proof: &Object, has_site: bool) -> bool {
        let is_set = |name: &str| proof.get(name).is_some_and(|it| !is_nothing(it));
        if is_set("uncertain") || is_set("open_tasks") {
            return false;
        }
        let failed = proof.get("failed").and_then(Value::as_array);
        let failed = failed.into_iter().flatten().filter_map(Value::as_object);
        let words = |action: &Object, name: &str| {
            let words = action.get(name).and_then(Value::as_str);
            words.unwrap_or_default().to_owned()
        };
        let mut failed = failed.map(|action| (words(action, "name"), words(action, "target")));
        failed.all(|(name, target)| is_misplaced(&name, &target) || (has_site && name == SITES))
    }

    /// Ends what still runs for the request, once its engine has ended.
    pub async fn close(&mut self) {
        self.videos.end().await;
        self.checks.end(self.is_done).await;
        for (key, op) in self.made.lost() {
            self.kept.lost(&op, &key).await;
        }
    }

    /// Takes the engine's word that the request is over.
    async fn finish(&mut self, finish: lines::Finish) -> Result<Finished, Ends> {
        self.is_over = true;
        self.beside_it.shows(&finish.tasks);
        (self.runs, self.news) = (finish.tasks, finish.news);
        self.keeps = finish.chat.is_object().then(|| chat::known(&finish.chat));
        self.summary = self.summed(&finish.chat);
        let changed = finish.proof.get("changed"); // Before a restart, too.
        let memory = self.remembered(&finish.turn);
        let is_stopped = finish.outcome == "stopped" || finish.code == "revoked";
        let memory = if is_stopped || ["invalid_start", "ended"].contains(&&*finish.code) {
            let how = if is_stopped { "stopped" } else { "failed" };
            let cut = memory.map(|turn| lines::cut_short(turn, &finish.receipts, how));
            self.memory = cut.and_then(|turn| chat::kept_turn(&turn.into())); // It grew.
            None
        } else {
            memory
        };
        if is_stopped {
            return Err(Ends::Stopped);
        }
        let is_completed = finish.outcome == "completed";
        let text = if is_completed {
            finish.reply
        } else {
            without_reply(&finish.code, &finish.error)?
        };
        let text = transcript::cut(&text);
        let turns = self.chat.get("turns").and_then(Value::as_array);
        let turns = turns.map_or(0, Vec::len) + 1;
        let context = self.context.as_ref();
        let context = context.map(|(event, is_estimate)| (event, *is_estimate, turns));
        let (made, ms) = self.written;
        let stats = events::stats(made, ms / 1000.0, context);
        self.is_done = is_completed && Self::is_complete(&finish.proof, self.made.is_site_ready());
        let pages = changed.and_then(Value::as_array).into_iter().flatten();
        let mut pages = pages.filter_map(Value::as_str);
        let has_pages = pages.any(|path| path.ends_with(".html"));
        let is_built = finish.proof.get("built") == Some(&true.into());
        let is_staged = !self.has_changed_a_site && self.beside.asked.contains(SITES);
        let has_site = is_staged || has_pages || is_built;
        Ok(Finished {
            replied: Replied {
                text,
                memory,
                stats,
                site_change: None,
            },
            site: has_site
                && is_completed
                && !self.has_changed_a_site
                && self.beside.tools.has(SITES),
            is_staged,
        })
    }

    /// Asks the tools what becomes of a site, if there is one. Whether they are to say it.
    pub async fn asks_the_tools(&mut self, finished: &mut Finished) -> bool {
        let Finished {
            replied,
            site,
            is_staged,
        } = finished;
        if *is_staged && !*site {
            replied.text.push_str(&incomplete()); // Nobody can say that the site is done.
        }
        if !*site {
            return false;
        }
        let asks = self.beside.tools.finish(&replied.text, *site);
        let is_asked = asks.await.is_ok();
        if !is_asked {
            self.nobody_knows(finished);
        }
        is_asked
    }

    /// The tools did not say how their work went.
    pub fn nobody_knows(&self, finished: &mut Finished) {
        let words = "What became of the work of a web request's tools is unknown";
        Log::new(Level::Warning, "web.tools.unknown", words).write();
        if finished.site && finished.is_staged {
            finished.replied.text.push_str(&incomplete());
        }
    }

    /// The end of a request. `said` is the word of the tools on theirs.
    pub async fn replied(&self, finished: Finished, said: Option<Object>) -> Result<Replied, Ends> {
        let mut replied = finished.replied;
        let said = said.unwrap_or_default();
        if let Some(reply) = said.get("reply") {
            replied.text = reply
                .as_str()
                .map_or_else(|| reply.to_string(), str::to_owned);
        }
        let is_unsure = self.made.is_unsure || self.beside.is_unsure;
        let text = told::told(&self.events.shown, &replied.text, is_unsure);
        replied.text = text.map_err(|error| super::workspace(&error))?;
        let change = said.get("site_change").and_then(Value::as_object);
        let change = change.filter(|change| !change.is_empty());
        let is_short = |change: &&Object| dumps(&(*change).clone().into()).len() < LONGEST_CHANGE;
        replied.site_change = change.filter(is_short).cloned();
        let is_lost = self.made.has_lost_a_change() && !self.has_changed_a_site;
        if is_lost && replied.site_change.is_none() && !replied.text.contains(INCOMPLETE) {
            replied.text.push_str(&incomplete());
        }
        let outcomes = self.made.outcomes();
        if !outcomes.is_empty() {
            replied.stats.insert("outcomes".to_owned(), outcomes.into());
        }
        if let Some(intent) = events::intent(&self.checks.allowed().intent().await) {
            replied.stats.insert("intent".to_owned(), intent.into());
        }
        Ok(replied)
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
        Some(if chat::is_readable(&memory) {
            memory
        } else {
            marks
        })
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

/// A file of the profile that its tools can write: never through a link, no pipe and nothing endless.
pub fn small(profile: &Path, folder: &str, name: &str) -> io::Result<Vec<u8>> {
    let file = Inside::open(profile, folder)?.file(name, OFlags::RDONLY)?;
    if !file.metadata()?.is_file() {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let mut kept = Vec::new();
    file.take(MOST_SMALL + 1).read_to_end(&mut kept)?;
    if kept.len() as u64 > MOST_SMALL {
        return Err(io::ErrorKind::FileTooLarge.into());
    }
    Ok(kept)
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

#[cfg(test)]
#[test]
fn a_file_that_the_tools_left_is_read_only_when_it_is_a_small_one() {
    let folder = jarvis_system::folder::Private::new(&std::env::temp_dir(), "jarvis-web-").unwrap();
    let at = |name: &str| folder.path().join(name);
    std::fs::write(at("good"), "{}").unwrap();
    std::fs::write(at("long"), vec![b' '; (1 << 20) + 1]).unwrap();
    std::os::unix::fs::symlink(at("good"), at("link")).unwrap();
    let pipe = rustix::fs::FileType::Fifo;
    let mode = rustix::fs::Mode::RWXU;
    rustix::fs::mknodat(rustix::fs::CWD, at("pipe"), pipe, mode, 0).unwrap();
    assert_eq!(small(folder.path(), ".", "good").unwrap(), b"{}");
    for name in ["long", "link", "pipe", "none"] {
        assert!(small(folder.path(), ".", name).is_err(), "{name}");
    }
}

fn own_name() -> String {
    let mut bytes = [0; 16];
    // An error leaves zeros: the file is then there already, and is not written over.
    let _ = aws_lc_rs::rand::fill(&mut bytes);
    hex(&bytes)
}
