//! The part of a reply that the engine makes. The worker in Python asks for it on its socket
//! (`webchat/turn_front.py`), `engine::turn` does it here, and the worker hears of each event before it
//! tells the page.
//!
//! The model's turns, the words that are added and the stop come from this program's own line. A
//! checkpoint goes by the worker, so that the events before it are in the request's file first.

use std::{
    collections::HashMap,
    ffi::OsString,
    io,
    os::fd::OwnedFd,
    path::PathBuf,
    pin::Pin,
    sync::{Arc, Mutex, OnceLock, PoisonError, Weak},
    time::Duration,
};

use anyhow::Context as _;
use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_tools_web::wire::{Later, Wire};
use serde::Deserialize;
use serde_json::{Map, Value, json, value::RawValue};
use tokio::{
    sync::{mpsc, oneshot, watch},
    task::spawn_blocking,
    time::timeout,
};

use super::{inbox::Inbox, line::Stop};
use crate::{
    engine::{
        chat::Exchange,
        model::{Client, Served},
        sandbox::{self, Lent, Prepared},
        shut::Shut,
        toolbox::Toolbox,
        tools::Starts,
        transcript::Picture,
        turn::{self, How, Limits, Programs, TurnAsked, TurnEnd, TurnEvent, Turns, Videos},
        usrview::Computer,
    },
    shown,
};

type Object = Map<String, Value>;

/// How many events may wait for the worker.
const EVENTS: usize = 8;
/// How long the engine and its tools may take to end once nobody follows them any more.
const ENDS: Duration = Duration::from_secs(20);

/// A request as the worker asks for its reply.
#[derive(Deserialize)]
pub struct Asked {
    profile: PathBuf,
    workspace: PathBuf,
    request: String,
    logged: String,
    account: String,
    session: String,
    words: String,
    history: Vec<Said>,
    summary: Option<Value>,
    pictures: Vec<Sent>,
    effort: String,
    sees: bool,
    window: Option<u64>,
    resume: Option<Object>,
    goes_on: bool,
    web_state: String,
    sites: Value,
    is_owner: bool,
    /// Whether the worker watches videos.
    watches: bool,
    /// The tasks that a request which goes on had listed.
    todos: Value,
}

/// An exchange of the chat.
#[derive(Deserialize)]
struct Said {
    request: String,
    reply: String,
    is_stopped: bool,
    memory: Option<Object>,
}

#[derive(Deserialize)]
struct Sent {
    name: String,
    mime: String,
    data: String,
}

/// What the server has for every request, as Python's settings are now.
#[derive(Deserialize)]
pub struct Has {
    is_usable: bool,
    engine: Starting,
    tools: Tooling,
    /// Where the modules of the tools are.
    modules: PathBuf,
    model: jarvis_model::server::Told,
    served: Serves,
    shown: shown::Told,
    chat: Object,
    coding: Object,
    shell_s: u64,
    setup: Object,
    log_level: String,
    folders: [PathBuf; 4],
    /// The file with the filters that are switched on and off.
    filters: PathBuf,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Starting {
    /// A test's stand-in for the engine, and whether a command may run.
    Command(Vec<String>, bool),
    Program(Program),
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Tooling {
    /// A test's own, for its one request.
    Command(Vec<String>),
    Toolbox(Toolbox),
}

#[derive(Clone, Deserialize, PartialEq)]
struct Program {
    engine: PathBuf,
    /// The package that opens pictures.
    pillow: PathBuf,
    /// Jarvis's own packages, which a command may use too, and that of the reverse engineering tool.
    packages: Vec<PathBuf>,
    rea: Option<PathBuf>,
    /// Whether systemd limits its memory.
    is_scoped: bool,
}

#[derive(Deserialize)]
struct Serves {
    name: String,
    temperature: Option<f64>,
    thinking_temperature: Option<f64>,
    logit_bias: Object,
    efforts: HashMap<String, String>,
    patience_s: f64,
}

/// The real engine, and what its sandbox and that of the tools see of this computer.
struct Engine {
    of: Program,
    lent: Arc<Lent>,
}

struct Here {
    is_usable: bool,
    engine: Result<Arc<Engine>, (Vec<OsString>, bool)>,
    tools: Arc<Tooling>,
    modules: PathBuf,
}

impl Programs for Here {
    fn is_usable(&self) -> bool {
        self.is_usable
    }

    fn engine(&self, asked: &TurnAsked, deny: Vec<String>) -> Later<'_, anyhow::Result<Prepared>> {
        let (profile, workspace) = (asked.profile.clone(), asked.workspace.clone());
        Box::pin(async move {
            match &self.engine {
                Ok(engine) => {
                    let mut ready = engine.lent.ready(profile, workspace, deny).await?;
                    engine.of.scopes(&mut ready.command);
                    Ok(ready)
                }
                Err((command, may_run)) => Ok(Prepared {
                    command: command.clone(),
                    tmp: std::fs::File::open("/dev/null")?.into(),
                    shared: jarvis_system::folder::Private::new(&std::env::temp_dir(), "jv-eg-")?,
                    shut: Shut::new(&deny, &workspace)?.told(),
                    may_run: *may_run,
                }),
            }
        })
    }

    fn tools(&self, asked: &TurnAsked, said: OwnedFd) -> Starts {
        let (tools, engine) = (self.tools.clone(), self.engine.as_ref().ok().cloned());
        let (profile, workspace) = (asked.profile.clone(), asked.workspace.clone());
        let command = move || match (&*tools, engine) {
            (Tooling::Command(command), _) => Ok(parts(command.clone())),
            (Tooling::Toolbox(tools), Some(engine)) => {
                let Lent { computer, view, .. } = &*engine.lent;
                let mut command = tools.command(&profile, &workspace, computer, view)?;
                engine.of.scopes(&mut command);
                Ok(command)
            }
            (Tooling::Toolbox(_), None) => Err(io::Error::other("no engine that is a program")),
        };
        Box::new(move || {
            Box::pin(async move {
                let command = spawn_blocking(command).await.map_err(io::Error::other)??;
                sandbox::start(&command, None, said).await
            })
        })
    }

    fn modules(&self) -> Option<PathBuf> {
        Some(self.modules.clone())
    }
}

fn parts(command: Vec<String>) -> Vec<OsString> {
    command.into_iter().map(Into::into).collect()
}

impl Asked {
    fn read(self, videos: Arc<dyn Videos>) -> anyhow::Result<TurnAsked> {
        let history = self.history.into_iter().map(|said| Exchange {
            request: said.request,
            reply: said.reply,
            is_stopped: said.is_stopped,
            memory: said.memory,
        });
        let pictures = self.pictures.into_iter().map(|sent| {
            Ok(Picture {
                name: sent.name,
                mime: sent.mime,
                data: BASE64_STANDARD.decode(sent.data)?,
            })
        });
        Ok(TurnAsked {
            profile: self.profile,
            workspace: self.workspace,
            // Nothing has to be held: the worker mounted the workspace, and nobody takes a mount away
            // before the service ends.
            held: Arc::new(()),
            request: self.request,
            logged: self.logged,
            account: self.account,
            session: self.session,
            words: self.words,
            history: history.collect(),
            summary: self.summary,
            pictures: pictures.collect::<anyhow::Result<_>>()?,
            effort: self.effort,
            sees: self.sees,
            window: self.window,
            resume: self.resume,
            goes_on: self.goes_on,
            web_state: self.web_state,
            sites: self.sites,
            has_changed_a_site: false,
            is_owner: self.is_owner,
            videos: self.watches.then_some(videos),
        })
    }
}

impl Has {
    fn server(
        self,
        wire: Arc<dyn Wire>,
        real: Option<Arc<Engine>>,
    ) -> anyhow::Result<turn::Server> {
        let [home, config, state, data] = self.folders;
        let engine = match self.engine {
            Starting::Command(command, may_run) => Err((parts(command), may_run)),
            Starting::Program(program) => Ok(real.unwrap_or_else(|| program.lends())),
        };
        let model = jarvis_model::server::Model::try_from(self.model);
        let served = Served {
            name: self.served.name,
            temperature: self.served.temperature,
            thinking_temperature: self.served.thinking_temperature,
            logit_bias: self.served.logit_bias,
            efforts: self.served.efforts,
            patience_s: self.served.patience_s,
            is_remote: model
                .as_ref()
                .is_ok_and(jarvis_model::server::Model::is_remote),
        };
        let model = model.ok().context("no model")?;
        Ok(turn::Server {
            programs: Arc::new(Here {
                is_usable: self.is_usable,
                engine,
                tools: Arc::new(self.tools),
                modules: self.modules,
            }),
            model: Arc::new(Client::new(Arc::new(model), served, Box::new(|_| false))),
            described: Default::default(),
            limits: Limits {
                chat: self.chat,
                coding: self.coding,
                shell_s: self.shell_s,
            },
            shown: Arc::new(shown::Shown::new(self.shown)?),
            folders: jarvis_settings::folders::Folders {
                home,
                config,
                state,
                data,
            },
            setup: self.setup,
            log_level: self.log_level,
            wire,
            networks: "/proc/net".into(),
            filters: self.filters,
        })
    }
}

impl Program {
    /// Takes away the scope that limits the memory, where there is no systemd for it.
    fn scopes(&self, command: &mut Vec<OsString>) {
        let end = command.iter().position(|part| part == "--");
        if let Some(end) = end.filter(|_| !self.is_scoped) {
            command.drain(..=end);
        }
    }

    fn lends(&self) -> Arc<Engine> {
        let lent = Lent {
            engine: self.engine.clone(),
            pillow: self.pillow.clone(),
            computer: Computer {
                usr: "/usr".into(),
                records: "/var/lib/pacman/local".into(),
                extra: self.packages.clone(),
                rea: self.rea.clone(),
            },
            view: Default::default(),
            scratch: Default::default(),
        };
        Arc::new(Engine {
            of: self.clone(),
            lent: Arc::new(lent),
        })
    }
}

/// The change of a site that a request proposed, once its reply is done.
pub struct Proposal {
    pub profile: String,
    pub request: String,
    pub sites: Value,
    pub change: Object,
    /// The user added words that the request never took.
    pub has_words_left: bool,
    /// Some task of its list is not done.
    pub has_tasks_left: bool,
    pub stop: Stop,
}

/// The sites a request begins with.
pub struct Begun {
    pub sites: Value,
    /// What the reply says of a change that the request had begun when a restart cut it.
    pub changed: Option<&'static str>,
}

/// The sites of accounts (`api::turn_sites`).
pub trait Sites: Send + Sync {
    /// Those of an account, for a request that begins or goes on.
    fn begin(&self, profile: &str, request: &str, goes_on: bool) -> anyhow::Result<Begun>;
    /// What the reply says of a change, and the site for its card.
    fn end(&self, proposal: &Proposal) -> anyhow::Result<(String, Option<Value>)>;
}

/// Whether an account is the owner's now.
pub type Owners = Arc<dyn Fn(&str) -> anyhow::Result<bool> + Send + Sync>;

/// What the requests of this program share.
pub struct Engines {
    owners: Owners,
    /// The way to the web of what is not asked for in a sandbox.
    wire: Arc<dyn Wire>,
    sites: OnceLock<Weak<dyn Sites>>,
    /// What Python's settings last said, and what was made of it.
    server: Mutex<Option<(String, Arc<turn::Server>)>>,
    /// Working out what a sandbox sees of the computer takes a while.
    engine: Mutex<Option<Arc<Engine>>>,
}

impl Engines {
    pub fn new(wire: Arc<dyn Wire>, owners: Owners) -> Self {
        Self {
            owners,
            wire,
            sites: OnceLock::new(),
            server: Mutex::default(),
            engine: Mutex::default(),
        }
    }

    pub fn with_sites(&self, sites: Weak<dyn Sites>) {
        let _ = self.sites.set(sites); // There is one.
    }

    fn engine(&self, program: &Program) -> Arc<Engine> {
        let mut kept = self.engine.lock().unwrap_or_else(PoisonError::into_inner);
        let same = kept.take().filter(|engine| engine.of == *program);
        kept.insert(same.unwrap_or_else(|| program.lends())).clone()
    }

    /// What `has` says, made once for as long as it says the same.
    pub fn server(&self, has: &RawValue) -> anyhow::Result<Arc<turn::Server>> {
        let mut kept = self.server.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some((of, server)) = &*kept
            && of == has.get()
        {
            return Ok(server.clone());
        }
        let read: Has = serde_json::from_str(has.get())?;
        let real = match &read.engine {
            Starting::Program(program) => Some(self.engine(program)),
            Starting::Command(..) => None,
        };
        let server = Arc::new(read.server(self.wire.clone(), real)?);
        *kept = Some((has.get().to_owned(), server.clone()));
        Ok(server)
    }

    /// Begins a request. It works only while [`Engaged::next`] is waited for.
    pub fn engage<'a>(
        &self,
        server: Arc<turn::Server>,
        asked: Asked,
        turns: Arc<dyn Turns>,
        inbox: &'a Inbox,
        stop: Stop,
    ) -> anyhow::Result<Engaged<'a>> {
        let (watches, watched) = mpsc::unbounded_channel();
        let todos = Arc::new(Mutex::new(asked.todos.clone()));
        let profile = asked
            .profile
            .file_name()
            .map(|it| it.to_string_lossy().into_owned());
        let profile = profile.context("no profile")?;
        let (request, goes_on) = (asked.request.clone(), asked.goes_on);
        let mut asked = asked.read(Arc::new(Page(watches)))?;
        let (events, told) = mpsc::channel(EVENTS);
        let (stops, stopped) = watch::channel(stop.is_set());
        let sites = self.sites.get().and_then(Weak::upgrade);
        let owners = self.owners.clone();
        let listed = todos.clone();
        inbox.read();
        let works = async move {
            let began = {
                let (profile, request, sites) = (profile.clone(), request.clone(), sites.clone());
                spawn_blocking(move || {
                    let sites = sites.map(|sites| sites.begin(&profile, &request, goes_on));
                    anyhow::Ok((owners(&profile)?, sites.transpose()?))
                })
            };
            let Ok(Ok((is_owner, began))) = began.await else {
                return failed("workspace");
            };
            asked.is_owner &= is_owner; // The account may take that right away, and only it gives it.
            let mut changed = None;
            if let Some(began) = began {
                (asked.sites, changed) = (began.sites, began.changed);
                asked.has_changed_a_site = changed.is_some();
            }
            let rows = asked.sites.clone();
            let end = turn::turn(&server, asked, events, turns, inbox, stopped).await;
            let mut said = ended(end);
            if let Some(words) = changed.filter(|_| said["end"] == "reply") {
                adds(&mut said, words);
            }
            let change = said["site_change"].as_object().filter(|it| !it.is_empty());
            let (Some(sites), Some(change)) = (sites, change.cloned()) else {
                return said;
            };
            inbox.close();
            let proposal = Proposal {
                profile,
                request,
                sites: rows,
                change,
                has_words_left: !inbox.waiting().is_empty(),
                has_tasks_left: has_open(&listed.lock().unwrap_or_else(PoisonError::into_inner)),
                stop,
            };
            let made = spawn_blocking(move || sites.end(&proposal)).await;
            let Ok(Ok((words, site))) = made else {
                return failed("workspace");
            };
            adds(&mut said, &words);
            said["site_change"] = Value::Null;
            said["site"] = site.into();
            said
        };
        Ok(Engaged {
            works: Box::pin(works),
            told,
            watched,
            stops,
            todos,
            end: None,
            is_over: false,
            kept: None,
            answers: None,
            inbox,
        })
    }
}

fn has_open(todos: &Value) -> bool {
    let mut rows = todos.as_array().into_iter().flatten();
    rows.any(|row| row["status"] != "completed")
}

fn adds(said: &mut Value, words: &str) {
    let text = said["text"].as_str().unwrap_or_default();
    said["text"] = format!("{text}\n\n{words}").into();
}

fn failed(why: &str) -> Value {
    json!({"say": "ended", "end": why, "memory": null, "web_state": null})
}

fn ended(end: TurnEnd) -> Value {
    let mut said = match end.how {
        How::Reply(reply) => json!({
            "say": "ended",
            "end": "reply",
            "text": reply.text,
            "memory": reply.memory,
            "summary": reply.summary,
            "stats": reply.stats,
            "site_change": reply.site_change,
        }),
        How::Stopped { memory } => json!({"say": "ended", "end": "stopped", "memory": memory}),
        How::Failed { why, memory } => {
            let why = format!("{why:?}").to_lowercase();
            json!({"say": "ended", "end": why, "memory": memory})
        }
    };
    said["web_state"] = end.web_state.into();
    said
}

type Watch = (Value, oneshot::Sender<Object>);

/// Has the worker watch videos.
struct Page(mpsc::UnboundedSender<Watch>);

impl Videos for Page {
    fn watch(&self, call: Value, _workspace: PathBuf) -> Later<'static, Object> {
        let (answers, answer) = oneshot::channel();
        let _ = self.0.send((call, answers));
        Box::pin(async { answer.await.unwrap_or_default() })
    }
}

/// A request that is under way.
pub struct Engaged<'a> {
    works: Pin<Box<dyn Future<Output = Value> + Send + 'a>>,
    told: mpsc::Receiver<TurnEvent>,
    watched: mpsc::UnboundedReceiver<Watch>,
    stops: watch::Sender<bool>,
    todos: Arc<Mutex<Value>>,
    end: Option<Value>,
    is_over: bool,
    /// Who waits for a checkpoint to be kept, and for an answer about a video.
    kept: Option<oneshot::Sender<()>>,
    answers: Option<oneshot::Sender<Object>>,
    inbox: &'a Inbox,
}

impl Engaged<'_> {
    pub fn stop(&self) {
        self.stops.send_replace(true);
    }

    /// The last checkpoint is on disk.
    pub fn kept(&mut self) {
        let _ = self.kept.take().map(|waits| waits.send(()));
    }

    pub fn watched(&mut self, answer: Object) {
        let _ = self.answers.take().map(|waits| waits.send(answer));
    }

    /// The next line for the worker, and None after the one that says how it ended. Whoever stops
    /// waiting for it loses nothing.
    pub async fn next(&mut self) -> Option<Value> {
        if self.is_over {
            return None;
        }
        loop {
            tokio::select! {
                biased;
                Some(event) = self.told.recv() => return Some(self.tells(event)),
                Some((call, answers)) = self.watched.recv() => {
                    self.answers = Some(answers);
                    return Some(json!({"say": "watch", "call": call}));
                }
                end = &mut self.works, if self.end.is_none() => self.end = Some(end),
                else => {
                    self.is_over = true;
                    return self.end.take();
                }
            }
        }
    }

    fn tells(&mut self, event: TurnEvent) -> Value {
        let (kind, value) = match event {
            TurnEvent::Step(step) => ("step", step.into()),
            TurnEvent::Context(reading) => ("context", reading.into()),
            TurnEvent::Compacted(sizes) => ("compacted", sizes.into()),
            TurnEvent::Todos(rows) => {
                let rows = Value::from(rows);
                rows.clone_into(&mut self.todos.lock().unwrap_or_else(PoisonError::into_inner));
                ("todos", rows)
            }
            TurnEvent::Steered(count) => {
                self.inbox.took(count);
                ("steered", self.inbox.taken_texts().into())
            }
            TurnEvent::ModelWait(ahead) => ("model_wait", ahead.into()),
            TurnEvent::Checkpoint(state, waits) => {
                self.kept = Some(waits);
                ("checkpoint", state.into())
            }
            TurnEvent::Spent(spent) => {
                let counts = [spent.prompt, spent.completion, spent.cached];
                ("spent", json!(counts))
            }
            TurnEvent::Picture(picture) => {
                let data = BASE64_STANDARD.encode(picture.data);
                ("picture", json!([data, picture.caption]))
            }
        };
        json!({"say": "told", "kind": kind, "value": value})
    }

    /// Ends a request that nobody follows any more. Nothing it does is kept from here on.
    pub async fn end(mut self) {
        self.stop();
        let ends = async {
            while self.next().await.is_some() {
                (self.kept, self.answers) = (None, None);
            }
        };
        let _ = timeout(ENDS, ends).await;
    }
}
