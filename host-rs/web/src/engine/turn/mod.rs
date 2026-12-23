//! One request of Jarvis Web from its start to its end, answered by the engine: `webchat/engine.py` and
//! `webchat/engine_turn.py` in Rust. Nothing calls it yet but its tests and `examples/turn.rs`.
//!
//! The caller owns the line for the model, keeps what is told and saves the end. This owns the engine,
//! its tools, the transcript, the audit log and the files of the workspace, and leaves nothing running.
//!
//! Until its next part is here, no tool beside the engine runs: each gets a no.

mod actions;
mod allowed;
mod checks;
mod events;
mod heard;
mod kept;
mod made;
mod reads;
mod start;
mod steps;

use std::{
    path::PathBuf,
    sync::{Arc, Mutex, PoisonError},
    time::{Duration, Instant},
};

use anyhow::Context as _;
use jarvis_gate::web::check::Message;
use jarvis_program::log::{Event as Log, Level};
use jarvis_tools_web::wire::{Later, Wire};
use serde_json::{Map, Value, json};
use tokio::{
    sync::{mpsc, watch},
    time::{sleep, timeout},
};

pub use events::TurnEvent;
pub use start::Limits;

use self::{
    actions::Actions,
    allowed::{Allowed, Given},
    checks::{Checks, Decides},
    events::Events,
    heard::Outside,
    kept::Kept,
    reads::Reads,
    start::Start,
};
use super::{
    calls::{self, Calls},
    chat::{self, Exchange},
    childlog::{ChildLog, Speaker},
    described::Described,
    earlier::earlier,
    filter::{Judge, is_nothing},
    model::Client,
    network::Network,
    sandbox::{Cut, Engine, Prepared},
    tools::{Answers, Object, Starts, Tools},
    transcript::Picture,
};
use crate::{
    shown::Shown,
    store::{chats::is_session, inside::Inside},
};

const PROTOCOL: u32 = 2; // `VERSION` in cli-rs/process/src/messages.rs
const INTERRUPTED: &str = jarvis_contracts::TEXTS
    .at("service")
    .at("interrupted")
    .words();
const UNREAD_PICTURES: &str = jarvis_contracts::TEXTS
    .at("request")
    .at("unread_pictures")
    .words();
/// Which checkpoints are this engine's.
const CHECKPOINT: u64 = 3;
/// A request that waits this long for the model is told how many are before it.
const TOLD_AFTER: Duration = Duration::from_secs(2);
/// The longest one call may have the model.
const HOLDS: Duration = Duration::from_secs(1800);
/// How long the engine has after a stop to end its commands and say what was done.
const LAST_WORDS: Duration = Duration::from_secs(3);
/// How often is looked at how far an answer is.
const LOOKS: Duration = Duration::from_millis(200);

/// What is asked for.
pub struct TurnAsked {
    /// The folder of the profile, and its workspace as it is mounted.
    pub profile: PathBuf,
    pub workspace: PathBuf,
    /// The request's own number, and its name in the log.
    pub request: String,
    pub logged: String,
    pub account: String,
    pub session: String,
    pub words: String,
    /// The whole chat before it, and the summary of its oldest exchanges.
    pub history: Vec<Exchange>,
    pub summary: Option<Value>,
    pub pictures: Arc<[Picture]>,
    /// The effort that was chosen, or "".
    pub effort: String,
    /// Whether the model sees pictures.
    pub sees: bool,
    /// The context that the model server serves.
    pub window: Option<u64>,
    /// What was kept of the request before a restart cut it.
    pub resume: Option<Object>,
    /// A restart cut it. Without a `resume` of this engine nobody knows what it did.
    pub goes_on: bool,
    /// What the chat's web tools found so far.
    pub web_state: String,
    pub sites: Value,
    /// Read from the account when the request starts or goes on, never from a file of the request.
    pub is_owner: bool,
}

/// How a request ended.
#[derive(Debug, Default, PartialEq)]
pub struct Replied {
    pub text: String,
    pub memory: Option<Object>,
    pub summary: Option<Object>,
    pub stats: Object,
}

#[derive(Debug, PartialEq)]
pub enum TurnEnd {
    Reply(Box<Replied>),
    /// With what the chat keeps of what was done.
    Stopped {
        memory: Option<Object>,
    },
    Failed {
        why: Why,
        memory: Option<Object>,
    },
}

/// Whose failure it was. The words for the user are the caller's.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Why {
    /// The sandbox, its files, or what came out of it.
    Workspace,
    /// The engine is not there or ended early, or the model was never given back.
    Model,
}

/// The line for the model, as the caller keeps it.
pub trait Turns: calls::Turns {
    /// How many are before this request, once that is another number than `told`.
    fn ahead(&self, told: Option<usize>) -> Later<'_, usize>;
}

/// What starts the programs of a request.
pub trait Programs: Send + Sync {
    /// Whether the engine can be started now.
    fn is_usable(&self) -> bool;
    /// Makes the sandbox of the engine. `deny` is what the user shut.
    fn engine(&self, asked: &TurnAsked, deny: Vec<String>) -> Later<'_, anyhow::Result<Prepared>>;
    /// What starts the tools beside it.
    fn tools(&self, asked: &TurnAsked) -> Starts;
}

/// What this server has for every request.
pub struct Server {
    pub programs: Arc<dyn Programs>,
    pub model: Arc<Client>,
    pub described: Described,
    pub limits: Limits,
    pub shown: Arc<Shown>,
    /// The folders of whoever runs this, to read a profile's settings with.
    pub folders: jarvis_settings::folders::Folders,
    /// What the tools beside the engine are told of this server: `in_rust`, `spotify`, `search_url`,
    /// `videos`.
    pub setup: Object,
    pub log_level: String,
    /// The way of a command to the web, and where this computer's own networks are told.
    pub wire: Arc<dyn Wire>,
    pub networks: PathBuf,
    /// The file with the filters that are switched on and off.
    pub filters: PathBuf,
}

/// The line of the caller, with what this request waited in it.
struct Waits {
    turns: Arc<dyn Turns>,
    told: mpsc::UnboundedSender<Option<usize>>,
    waited: Mutex<Duration>,
    /// Since when it has the model.
    held: watch::Sender<Option<Instant>>,
}

impl calls::Turns for Waits {
    fn want(&self) {
        self.turns.want();
    }

    fn turn(&self) -> Later<'_, ()> {
        Box::pin(async move {
            let began = Instant::now();
            let mut told = None;
            let waits = async {
                sleep(TOLD_AFTER).await;
                loop {
                    let ahead = self.turns.ahead(told).await;
                    told = Some(ahead);
                    let _ = self.told.send(told);
                }
            };
            tokio::select! {
                biased;
                () = self.turns.turn() => {}
                () = waits => {}
            }
            *self.waited.lock().unwrap_or_else(PoisonError::into_inner) += began.elapsed();
            if told.is_some() {
                let _ = self.told.send(None);
            }
            self.held.send_replace(Some(Instant::now()));
        })
    }

    fn leaves(&self) {
        self.held.send_replace(None);
        self.turns.leaves();
    }
}

impl Waits {
    fn waited(&self) -> Duration {
        *self.waited.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Returns when one call has had the model for too long.
    async fn is_held_too_long(&self) {
        let mut held = self.held.subscribe();
        loop {
            let since = *held.borrow_and_update();
            let Some(since) = since else {
                if held.changed().await.is_err() {
                    return std::future::pending().await;
                }
                continue;
            };
            tokio::select! {
                () = sleep(HOLDS.saturating_sub(since.elapsed())) => return,
                _ = held.changed() => {}
            }
        }
    }
}

/// Why a request ends without a reply of the engine.
#[derive(Debug, PartialEq)]
enum Ends {
    Stopped,
    Failed(Why),
}

impl From<events::Unheard> for Ends {
    fn from(_: events::Unheard) -> Self {
        Self::Stopped
    }
}

/// Until its tools are here, a request has no question of theirs to answer.
struct NoAnswers;

impl Answers for NoAnswers {
    fn scope(&self) -> Later<'_, (String, Object)> {
        Box::pin(async { ("READ".to_owned(), Object::new()) })
    }

    fn is_complete<'a>(&'a self, _reply: &'a str) -> Later<'a, bool> {
        Box::pin(async { false })
    }

    fn follow(&self, addresses: Vec<String>) -> Later<'_, Vec<String>> {
        let no = reads::UNCHECKED.to_owned();
        Box::pin(async move { vec![no; addresses.len()] })
    }
}

/// Answers a request. `stop` ends it, and no event comes after that.
pub async fn turn(
    server: &Server,
    asked: TurnAsked,
    events: mpsc::Sender<TurnEvent>,
    turns: Arc<dyn Turns>,
    stop: watch::Receiver<bool>,
) -> TurnEnd {
    let resumes = asked.resume.as_ref();
    let is_ours = resumes.is_some_and(|it| it.get("version") == Some(&CHECKPOINT.into()));
    let is_cut = resumes.is_some() || asked.goes_on;
    let is_usable = server.programs.is_usable();
    let told = |text: &str| {
        TurnEnd::Reply(Box::new(Replied {
            text: text.to_owned(),
            ..Replied::default()
        }))
    };
    if is_cut && !(is_ours && is_usable) {
        return told(INTERRUPTED); // Nobody knows what was done, and it is not to be done twice.
    }
    if !is_usable {
        return TurnEnd::Failed {
            why: Why::Model,
            memory: None,
        };
    }
    if !asked.pictures.is_empty() && !asked.sees {
        return told(UNREAD_PICTURES);
    }
    let mut run = Run::new(server, &asked, events, turns, stop);
    match run.reply().await {
        Ok(reply) => TurnEnd::Reply(Box::new(reply)),
        Err(Ends::Stopped) => TurnEnd::Stopped { memory: run.memory },
        Err(Ends::Failed(why)) => TurnEnd::Failed {
            why,
            memory: run.memory,
        },
    }
}

fn workspace(error: &anyhow::Error) -> Ends {
    // Its words may name a file of the user.
    let kind = error
        .downcast_ref::<std::io::Error>()
        .map(std::io::Error::kind);
    let kind = kind.unwrap_or(std::io::ErrorKind::Other);
    Log::new(
        Level::Error,
        "web.request.unprepared",
        "A request could not be given to the engine",
    )
    .error(format_args!("{kind:?}"))
    .write();
    Ends::Failed(Why::Workspace)
}

struct Run<'a> {
    server: &'a Server,
    asked: &'a TurnAsked,
    events: Option<mpsc::Sender<TurnEvent>>,
    turns: Arc<dyn Turns>,
    stop: watch::Receiver<bool>,
    /// How long the engine may take, the waiting for the model not counted.
    limit: Duration,
    /// What the chat keeps of a request that gave no reply.
    memory: Option<Object>,
}

impl<'a> Run<'a> {
    fn new(
        server: &'a Server,
        asked: &'a TurnAsked,
        events: mpsc::Sender<TurnEvent>,
        turns: Arc<dyn Turns>,
        stop: watch::Receiver<bool>,
    ) -> Self {
        Self {
            server,
            asked,
            events: Some(events),
            turns,
            stop,
            limit: Duration::from_secs_f64(start::longest_s(&server.limits)),
            memory: None,
        }
    }

    fn settings(&self) -> anyhow::Result<Map<String, Value>> {
        let file = self.asked.profile.join("config/jarvis/config.toml");
        let read = jarvis_settings::load(&file, &self.server.folders);
        // What is wrong with them may quote them.
        Ok(read.ok().context("the settings cannot be read")?.values)
    }

    /// What was done before a restart, for `start`.
    fn resumed(&self) -> Option<Value> {
        let kept = self.asked.resume.as_ref()?;
        let state = kept.get("state").filter(|state| !state.is_null())?;
        let finished = kept.get("finished").cloned().unwrap_or_else(|| json!({}));
        Some(json!({"checkpoint": state, "finished": finished, "steers": self.steers()}))
    }

    /// The words added before a restart, which the engine had taken.
    fn steers(&self) -> Vec<String> {
        let kept = self.asked.resume.as_ref().and_then(|it| it.get("steers"));
        let kept = kept.and_then(Value::as_array).into_iter().flatten();
        kept.filter_map(|it| Some(it.as_str()?.to_owned()))
            .collect()
    }

    /// The second at which the request began, also before a restart.
    fn began(&self) -> i64 {
        let kept = self.asked.resume.as_ref().and_then(|it| it.get("work"));
        let kept = kept.and_then(|work| work["began"].as_i64());
        kept.unwrap_or_else(|| jiff::Timestamp::now().as_second())
    }

    fn tools(&self, window: u64, began: i64) -> Tools {
        let (asked, server) = (self.asked, self.server);
        let words: Vec<_> = std::iter::once(asked.words.clone())
            .chain(self.steers())
            .collect();
        let limits = &server.limits;
        let mut setup = server.setup.clone();
        let own = json!({
            "vision": asked.sees,
            "limits": {"chat": limits.chat, "coding": limits.coding, "shell_s": limits.shell_s},
            "window": window,
            "effort": asked.effort,
            "run_id": asked.request,
            "session": asked.session,
            "began": began,
            "web_state": asked.web_state,
            "web_owner": asked.is_owner,
            "sites": asked.sites,
            "words": words.join("\n"),
        });
        if let Value::Object(own) = own {
            setup.extend(own);
        }
        // Nothing is said by them yet: they only tell what they are.
        let (said, _) = mpsc::unbounded_channel();
        Tools::new(
            server.programs.tools(asked),
            setup,
            Arc::new(NoAnswers),
            said,
        )
    }

    /// What the user's words let this request change.
    fn allowed(&self, calls: &Arc<Calls>, records: Arc<Inside>) -> Allowed {
        let asked = self.asked;
        let history = asked.history.iter().flat_map(|exchange| {
            let memory = exchange.memory.as_ref();
            let actions = memory.and_then(|memory| memory.get("actions"));
            let said = |role: &str, content: &str| Message {
                role: role.to_owned(),
                content: content.to_owned(),
                stopped: false,
                acted: false,
            };
            let reply = Message {
                stopped: exchange.is_stopped,
                acted: actions.is_some_and(|actions| !is_nothing(actions)),
                ..said("assistant", &exchange.reply)
            };
            [said("user", &exchange.request), reply]
        });
        let words = std::iter::once(asked.words.clone()).chain(self.steers());
        Allowed::new(Given {
            calls: calls.clone(),
            model_s: self.server.model.patience_s(),
            workspace: asked.workspace.clone(),
            records,
            session: is_session(&asked.session).then(|| asked.session.clone()),
            run: asked.request.clone(),
            history: history.collect(),
            words: words.collect(),
            stop: self.stop.clone(),
        })
    }

    async fn reply(&mut self) -> Result<Replied, Ends> {
        let (asked, server) = (self.asked, self.server);
        let settings = self.settings().map_err(|error| workspace(&error))?;
        let deny = settings["files"]["deny"].as_array().into_iter().flatten();
        let deny = deny
            .filter_map(|it| Some(it.as_str()?.to_owned()))
            .collect();
        let kept = Kept::of(asked, &settings["privacy"]).await;
        let (kept, records) = kept.map_err(|error| workspace(&error.into()))?;
        let prepared = server.programs.engine(asked, deny).await;
        let prepared = prepared.map_err(|error| workspace(&error))?;
        let (told, answers) = mpsc::unbounded_channel();
        let (waiting, waits) = mpsc::unbounded_channel();
        let turns = Arc::new(Waits {
            turns: self.turns.clone(),
            told: waiting,
            waited: Mutex::default(),
            held: watch::Sender::new(None),
        });
        let calls = Calls::new(server.model.clone(), turns.clone(), told);
        let words = std::iter::once(asked.words.clone()).chain(self.steers());
        let outside = Arc::new(Outside::new(words.collect(), server.filters.clone()));
        // The web is the owner's own: nobody judges where their commands go.
        let judge = Judge::new(calls.clone(), outside.clone());
        let judge = (!asked.is_owner).then(|| Arc::new(judge));
        let network = Network::open(
            prepared.shared.path(),
            outside.clone(),
            judge,
            server.wire.clone(),
            &server.networks,
        );
        let checks = Decides {
            allowed: self.allowed(&calls, records),
            actions: Actions::of(&settings["boundaries"]).into(),
            network: network.map_err(|error| workspace(&error.into()))?,
            no_command: prepared.no_command(),
        };
        let checks = Checks::new(checks, kept.clone());
        let speaker = Speaker {
            program: "jarvis-engine",
            request: asked.logged.clone(),
            account: asked.account.clone(),
            modules: None,
        };
        let (log, said) = ChildLog::new(speaker).map_err(|error| workspace(&error.into()))?;
        let engine = prepared.start(said).await;
        let engine = engine.map_err(|error| workspace(&error.into()))?;
        let window = start::window(asked.window);
        let started = self.began();
        let mut tools = self.tools(window, started);
        let events = self.events.take().ok_or(Ends::Stopped)?;
        let events = Events::new(events, server.shown.clone());
        let reads = Reads::new(
            asked,
            &self.steers(),
            started,
            events,
            kept,
            checks,
            outside,
        );
        let began = Instant::now();
        let mut talk = Talk {
            engine,
            calls: calls.clone(),
            turns,
            answers,
            waits,
            stop: self.stop.clone(),
            reads,
            limit: self.limit,
            began,
            leaves: None,
        };
        let said = self.talk(&mut talk, &mut tools, &prepared, window).await;
        calls.close().await;
        tools.close().await;
        let Talk {
            engine, mut reads, ..
        } = talk;
        let has_ended = engine.end().await;
        reads.close().await;
        log.close().await;
        ended(has_ended, began.elapsed());
        let (reply, memory) = reads.over();
        self.memory = memory;
        let mut replied = said?;
        replied.memory = self.memory.take();
        reply.replied(&replied.text, began.elapsed()).await;
        Ok(replied)
    }

    /// Gives the engine the request and answers it until its reply.
    async fn talk(
        &self,
        talk: &mut Talk,
        tools: &mut Tools,
        prepared: &Prepared,
        window: u64,
    ) -> Result<Replied, Ends> {
        let (asked, server) = (self.asked, self.server);
        let budgets = start::Budgets::of(&server.limits);
        let folded = asked.summary.as_ref().and_then(|it| it["folded"].as_u64());
        let folded = usize::try_from(folded.unwrap_or(0)).unwrap_or(usize::MAX);
        let unfolded = asked.history.get(folded..).unwrap_or_default();
        let chat =
            chat::data(unfolded, asked.summary.as_ref()).map_err(|error| workspace(&error))?;
        if asked.resume.is_none() {
            talk.reads.kept.asked(asked).await;
        }
        talk.reads.begin(&chat).await?;
        let hello = json!({"type": "hello", "versions": [PROTOCOL], "log_level": server.log_level});
        talk.write(&hello).await;
        let described = async {
            let said = server.described.of(tools, &asked.profile).await?;
            let (profile, session) = (asked.profile.clone(), asked.session.clone());
            let zone = jiff::tz::TimeZone::system();
            let told = tokio::task::spawn_blocking(move || earlier(&profile, &session, &zone));
            anyhow::Ok((said, told.await??))
        };
        let mut stop = self.stop.clone();
        let (said, told) = tokio::select! {
            biased;
            _ = stop.wait_for(|is_set| *is_set) => return Err(Ends::Stopped),
            described = described => described.map_err(|error| workspace(&error))?,
        };
        let resumed = self.resumed();
        let steers = self.steers();
        // Words that were added before the engine began stand with the first ones.
        let waiting = steers
            .iter()
            .filter(|_| asked.resume.is_some() && resumed.is_none());
        let line = Start {
            request: &asked.request,
            logged: &asked.logged,
            session: &asked.session,
            words: std::iter::once(&*asked.words)
                .chain(waiting.map(String::as_str))
                .collect(),
            beside: if resumed.is_some() {
                Vec::new() // The checkpoint holds what stood beside the words.
            } else {
                talk.reads.beside(asked, tools).await
            },
            pictures: &asked.pictures,
            effort: start::starts_at(&asked.effort, !asked.pictures.is_empty()),
            window,
            sees: asked.sees,
            shell_s: server.limits.shell_s,
            chat: &chat,
            shut: &prepared.shut,
            resume: resumed,
        };
        let line = line.line(&budgets, &said, &told);
        talk.write(&line).await;
        talk.reads.offers(&line["tools"]);
        talk.until_reply().await
    }
}

fn ended(has_ended: bool, took: Duration) {
    let (level, words) = if has_ended {
        (Level::Info, "The engine's sandbox ended")
    } else {
        (Level::Error, "The engine's sandbox did not end")
    };
    Log::new(level, "sandbox.ended", words).took(took).write();
}

/// A request while the engine works on it.
struct Talk {
    engine: Engine,
    calls: Arc<Calls>,
    turns: Arc<Waits>,
    answers: mpsc::UnboundedReceiver<calls::Told>,
    waits: mpsc::UnboundedReceiver<Option<usize>>,
    stop: watch::Receiver<bool>,
    reads: Reads,
    limit: Duration,
    began: Instant,
    /// Until when it is heard, once it did not take a line.
    leaves: Option<Instant>,
}

impl Talk {
    /// Sends a line. An engine that does not take it is ended, once it could say what it had begun to.
    async fn write(&mut self, line: &Value) {
        let line = format!("{line}\n");
        if self.engine.input.write(line.as_bytes()).await.is_err() {
            self.leaves
                .get_or_insert_with(|| Instant::now() + LAST_WORDS);
        }
    }

    async fn until_reply(&mut self) -> Result<Replied, Ends> {
        let said = self.lines().await;
        if said == Err(Ends::Stopped) && !self.reads.is_over() {
            self.last_words().await;
        }
        said
    }

    async fn lines(&mut self) -> Result<Replied, Ends> {
        let turns = self.turns.clone();
        let held = turns.is_held_too_long();
        tokio::pin!(held);
        let mut looks = tokio::time::interval(LOOKS);
        let mut stop = self.stop.clone();
        loop {
            let limit = self.began + self.limit + self.turns.waited();
            let ends = self.leaves.map_or(limit, |leaves| leaves.min(limit));
            self.engine.output.until(ends);
            tokio::select! {
                biased;
                _ = stop.wait_for(|is_set| *is_set) => return Err(Ends::Stopped),
                Some(told) = self.answers.recv() => self.answered(told).await?,
                Some(ahead) = self.waits.recv() => {
                    self.reads.events.tell(TurnEvent::ModelWait(ahead)).await?;
                }
                () = &mut held => return Err(Ends::Failed(Why::Model)),
                Some((question, answer)) = self.reads.checks.next() => {
                    self.reads.checked(&question, answer);
                    self.says().await;
                }
                line = self.engine.output.next() => {
                    let line = match line {
                        Ok(Some(line)) => line,
                        Err(Cut::TooLong) => return Err(Ends::Failed(Why::Workspace)),
                        Ok(None) | Err(Cut::Silent | Cut::Late | Cut::Lost) => {
                            return Err(Ends::Failed(Why::Model));
                        }
                    };
                    if let Some(reply) = self.reads.line(&line, &self.calls, false).await? {
                        return Ok(reply);
                    }
                    self.says().await;
                }
                _ = looks.tick() => self.reads.progress(self.calls.written()).await?,
            }
        }
    }

    /// Sends what the line just read is answered with.
    async fn says(&mut self) {
        for line in std::mem::take(&mut self.reads.says) {
            self.write(&line).await;
        }
    }

    async fn answered(&mut self, told: calls::Told) -> Result<(), Ends> {
        let line = self.reads.answered(told).await?;
        if let Some(line) = line {
            self.write(&line).await;
        }
        Ok(())
    }

    /// Has the engine end its commands, and takes what it says was done.
    async fn last_words(&mut self) {
        let stop = json!({"type": "stop", "request": self.reads.request});
        self.engine.output.until(Instant::now() + LAST_WORDS);
        self.write(&stop).await;
        let words = async {
            while let Ok(Some(line)) = self.engine.output.next().await {
                let said = self.reads.line(&line, &self.calls, true).await;
                if !matches!(said, Ok(None)) {
                    return;
                }
            }
        };
        let _ = timeout(LAST_WORDS, words).await;
    }
}

#[cfg(test)]
mod tests;
