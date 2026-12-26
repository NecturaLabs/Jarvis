//! One request of Jarvis Web from its start to its end, answered by the engine. `runs/engine.rs` calls it,
//! and so does `examples/turn.rs` for the tests and the benchmarks.
//!
//! The caller owns the line for the model, keeps what is told and saves the end. This owns the engine,
//! its tools, the transcript, the audit log and the files of the workspace, and leaves nothing running.

mod allowed;
mod beside;
mod checks;
mod compact;
mod download;
mod events;
pub mod heard;
mod kept;
pub mod links;
mod lookups;
mod made;
mod purpose;
mod reads;
mod resumed;
pub mod start;
mod steps;
mod videos;

use std::{
    os::fd::OwnedFd,
    path::PathBuf,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::{Duration, Instant},
};

use anyhow::Context as _;
use jarvis_engine::agent::news_of;
use jarvis_filter::Filters;
use jarvis_gate::web::check::{Message, did_something};
use jarvis_program::log::{Event as Log, Level};
use jarvis_records::actions;
use jarvis_tools_web::{
    client,
    wire::{Later, Wire},
};
use serde_json::{Map, Value, json};
use tokio::{
    sync::{mpsc, watch},
    time::{sleep, timeout},
};

pub use events::TurnEvent;
pub use start::Limits;
pub use videos::Videos;

use self::{
    actions::Actions,
    allowed::{Allowed, Given},
    beside::{Beside, Judges},
    checks::{Checks, Decides},
    download::{Done, Downloading, Downloads},
    events::Events,
    heard::Outside,
    kept::Kept,
    links::Links,
    lookups::Lookups,
    purpose::{Purpose, Standing},
    reads::{Finished, Reads, With},
    start::Start,
    videos::Watched,
};
use super::{
    calls::{self, Calls},
    chat::{self, Exchange},
    childlog::{ChildLog, Speaker},
    described::Described,
    filter::{Judge, Refusal, Request as _},
    meter::{Clock, Meters},
    model::Client,
    network::Network,
    rooms::{self, Order, Room, Rooms, Showing, Stays, Taken},
    sandbox::{APPS, Cut, Prepared},
    tools::{Answers, Object, Said, Starts, Tools},
    transcript::Picture,
};
use crate::{
    runs::inbox::Inbox,
    shown::Shown,
    store::{chats::is_session, inside::Inside},
};

const PROTOCOL: u32 = 2; // `VERSION` in cli-rs/process/src/messages.rs
const INTERRUPTED: &str = jarvis_contracts::TEXTS
    .at("service")
    .at("interrupted")
    .words();
/// How long commands that go on after a request wait to be looked at.
const LAST_LOOK: Duration = Duration::from_secs(60);
const UNJUDGED: &str = jarvis_contracts::TEXTS
    .at("site_check")
    .at("unjudged")
    .words();
const UNREAD_PICTURES: &str = jarvis_contracts::TEXTS
    .at("request")
    .at("unread_pictures")
    .words();
/// Which checkpoints are this engine's.
const CHECKPOINT: u64 = 4;
/// How long a command may go on beside the chat: the owner's, and a tester's.
const OWNER_S: u64 = 4 * 3600;
const TESTER_S: u64 = 3600;
/// A request that waits this long for the model is told how many are before it.
const TOLD_AFTER: Duration = Duration::from_secs(2);
/// The longest one call may have the model.
const HOLDS: Duration = Duration::from_secs(1800);
/// How long the engine has after a stop to end its commands and say what was done.
const LAST_WORDS: Duration = Duration::from_secs(3);
/// How long the tools may take to say how their work went. The wait for the model is not theirs.
const FINISHES: Duration = Duration::from_secs(60);
/// What the tools beside the engine are in the log.
const TOOLS: &str = "web-tools";
/// How often is looked at how far an answer is.
const LOOKS: Duration = Duration::from_millis(200);

/// Waits for a stop, or for the end of whoever could stop it.
async fn is_set(stop: &mut watch::Receiver<bool>) {
    let _ = stop.wait_for(|is_set| *is_set).await;
}

/// What is asked for.
pub struct TurnAsked {
    /// The folder of the profile, and its workspace as it is mounted.
    pub profile: PathBuf,
    pub workspace: PathBuf,
    /// What keeps the workspace mounted, if anything has to. A file that is being saved holds it, too.
    pub held: Arc<dyn Send + Sync>,
    /// The request's own number, and its name in the log.
    pub request: String,
    pub logged: String,
    pub account: String,
    pub session: String,
    pub words: String,
    /// The whole chat before it, and the summary of its oldest exchanges.
    pub history: Vec<Exchange>,
    pub summary: Option<Value>,
    /// What else the chat keeps for the engine (`chat::known`).
    pub known: Object,
    /// Only the chat is summed up, with what the user wants kept in mind, or "". There are no words then.
    pub compact: Option<String>,
    pub pictures: Arc<[Picture]>,
    /// The effort that was chosen, or "".
    pub effort: String,
    /// Where the user is, or "" for where this computer is.
    pub timezone: String,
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
    /// The address of the site that the chat's latest replies delivered, or "".
    pub chat_site: String,
    /// The same with where it is, as the user opens it.
    pub site_link: String,
    /// What the model is told beside the user's words when that site is offline now, or "".
    pub offline: String,
    /// The chat changed something after that.
    pub chat_went_on: bool,
    /// It had begun to change a site when a restart cut it. Whoever asks tells how that ended.
    pub has_changed_a_site: bool,
    /// Read from the account when the request starts or goes on, never from a file of the request.
    pub is_owner: bool,
    /// What watches videos for it, if anything does.
    pub videos: Option<Arc<dyn Videos>>,
}

impl TurnAsked {
    /// The last request that the user sent before this one, and all that was answered since.
    fn went_before(&self) -> &[Exchange] {
        let is_theirs = |exchange: &Exchange| news_of(&exchange.request).is_none();
        let last = self.history.iter().rposition(is_theirs);
        last.map_or(&[], |last| &self.history[last..])
    }

    /// The user's words that this request works for. A command that ends begins a turn without any: what stands
    /// there was printed. It goes on with the last request that the user sent, unless they stopped it since.
    fn said(&self) -> Option<&str> {
        if news_of(&self.words).is_none() {
            return Some(&self.words);
        }
        let before = self.went_before();
        let is_stopped = before.iter().any(|exchange| exchange.is_stopped);
        let last = before.first().filter(|_| !is_stopped)?;
        Some(&last.request)
    }

    /// The chat before those words. A turn that a command began goes on with the exchange before it.
    fn said_before(&self) -> Vec<Message> {
        let went_on = if news_of(&self.words).is_some() {
            self.went_before().len()
        } else {
            0
        };
        let before = &self.history[..self.history.len() - went_on];
        let mut said: Vec<Message> = Vec::with_capacity(2 * before.len());
        for exchange in before {
            let memory = exchange.memory.as_ref();
            let actions = memory.and_then(|memory| memory.get("actions"));
            let mut reply = Message {
                role: "assistant".to_owned(),
                content: exchange.reply.clone(),
                stopped: exchange.is_stopped,
                acted: actions.is_some_and(did_something),
            };
            if news_of(&exchange.request).is_none() {
                said.push(Message {
                    role: "user".to_owned(),
                    content: exchange.request.clone(),
                    stopped: false,
                    acted: false,
                });
            } else if let Some(last) = said.pop() {
                reply.acted |= last.acted;
            } else {
                continue; // Nothing of the user's is left before it.
            }
            said.push(reply);
        }
        said
    }

    /// The chat as the engine is given it, and how many exchanges before it a summary covers.
    fn chat(&self) -> anyhow::Result<(Object, u64)> {
        let folded = self.summary.as_ref().and_then(|it| it["folded"].as_u64());
        let folded = folded.unwrap_or(0);
        let from = usize::try_from(folded).unwrap_or(usize::MAX);
        let unfolded = self.history.get(from..).unwrap_or_default();
        let mut chat = chat::data(unfolded, self.summary.as_ref(), &self.known)?;
        // The engine keeps which groups of tools it loaded only for a chat that has a list of them.
        chat.entry("groups").or_insert_with(|| json!([]));
        Ok((chat, folded))
    }
}

/// How a request ended.
#[derive(Debug, Default, PartialEq)]
pub struct Replied {
    pub text: String,
    pub memory: Option<Object>,
    pub stats: Object,
    /// What the user has yet to agree to of one of their sites.
    pub site_change: Option<Object>,
}

#[derive(Debug, PartialEq)]
pub struct TurnEnd {
    pub how: How,
    /// What the chat's web tools found so far, to keep with it. None changes nothing.
    pub web_state: Option<String>,
    /// The summary of the chat's oldest exchanges that the request made, however it ended.
    pub summary: Option<Object>,
    /// What else the chat keeps for the engine. None changes nothing.
    pub known: Option<Object>,
}

#[derive(Debug, PartialEq)]
pub enum How {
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

impl From<How> for TurnEnd {
    /// The end of a request that no engine worked on.
    fn from(how: How) -> Self {
        Self {
            how,
            web_state: None,
            summary: None,
            known: None,
        }
    }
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
    /// What starts the tools beside it, with `said` as their standard error.
    fn tools(&self, asked: &TurnAsked, apps: PathBuf, said: OwnedFd) -> Starts;
    /// Where the Python modules of what reads pages for the tools are.
    fn modules(&self) -> Option<PathBuf>;
}

/// What this server has for every request.
pub struct Server {
    pub programs: Arc<dyn Programs>,
    /// What the commands of each account take.
    pub meters: Arc<Meters>,
    /// The commands that go on beside the chats.
    pub rooms: Arc<Rooms>,
    pub model: Arc<Client>,
    pub described: Described,
    pub limits: Limits,
    pub shown: Arc<Shown>,
    /// The folders of whoever runs this, to read a profile's settings with.
    pub folders: jarvis_settings::folders::Folders,
    /// What the tools beside the engine are told of this server: `version`, `spotify`, `search_url`,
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
    waited: Mutex<Waited>,
    /// Since when it has the model.
    held: watch::Sender<Option<Instant>>,
}

#[derive(Default)]
struct Waited {
    before: Duration,
    /// Since when it waits again.
    since: Option<Instant>,
}

impl calls::Turns for Waits {
    fn want(&self) {
        self.turns.want();
    }

    fn turn(&self) -> Later<'_, ()> {
        Box::pin(async move {
            self.lock().since = Some(Instant::now());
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
            self.over();
            if told.is_some() {
                let _ = self.told.send(None);
            }
            self.held.send_replace(Some(Instant::now()));
        })
    }

    fn leaves(&self) {
        self.over();
        self.held.send_replace(None);
        self.turns.leaves();
    }
}

impl Waits {
    fn lock(&self) -> MutexGuard<'_, Waited> {
        self.waited.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// It waits no more.
    fn over(&self) {
        let mut waited = self.lock();
        if let Some(since) = waited.since.take() {
            waited.before += since.elapsed();
        }
    }

    fn waited(&self) -> Duration {
        let waited = self.lock();
        let now = waited.since.map(|since| since.elapsed());
        waited.before + now.unwrap_or_default()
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

/// Answers what the tools beside the engine ask.
struct Asked {
    allowed: Arc<Allowed>,
    /// None: nobody judges where the owner's own requests go.
    judge: Option<Arc<Judge>>,
    /// None: nobody judges what is built.
    purpose: Option<Arc<Purpose>>,
}

impl Answers for Asked {
    fn scope(&self) -> Later<'_, (String, Object)> {
        Box::pin(async move {
            let (label, mut read) = self.allowed.scope().await;
            let stands = match &self.purpose {
                Some(purpose) => purpose.stands().await,
                None => Standing::Fine,
            };
            // Why nothing of the work is opened to others now.
            match stands {
                Standing::Fine => None,
                Standing::Refused(says) => read.insert("held".to_owned(), says.into()),
                Standing::Unjudged => read.insert("held".to_owned(), UNJUDGED.into()),
            };
            (label, read)
        })
    }

    fn follow(&self, addresses: Vec<String>) -> Later<'_, Vec<String>> {
        Box::pin(async move {
            let Some(judge) = &self.judge else {
                return vec![String::new(); addresses.len()];
            };
            let told = judge.links(&addresses).await;
            let why = told
                .into_iter()
                .map(|refused| refused.map_or("", |it| it.text()));
            why.map(str::to_owned).collect()
        })
    }
}

/// Answers a request. `inbox` has what the user adds to it, and `TurnEvent::Steered` tells how many of
/// those words the engine took. `stop` ends it. What the engine still says of its work after a stop is
/// told, but nothing begins any more.
pub async fn turn(
    server: &Server,
    asked: TurnAsked,
    events: mpsc::Sender<TurnEvent>,
    turns: Arc<dyn Turns>,
    inbox: &Inbox,
    stop: watch::Receiver<bool>,
) -> TurnEnd {
    let resumes = asked.resume.as_ref();
    let is_whole = resumes.is_some_and(|it| resumed::is_whole(it, &asked.request));
    let is_cut = resumes.is_some() || asked.goes_on;
    let is_usable = server.programs.is_usable();
    let told = |text: &str| {
        TurnEnd::from(How::Reply(Box::new(Replied {
            text: text.to_owned(),
            ..Replied::default()
        })))
    };
    if is_cut && !(is_whole && is_usable) {
        return told(INTERRUPTED); // Nobody knows what was done, and it is not to be done twice.
    }
    if !is_usable {
        return TurnEnd::from(How::Failed {
            why: Why::Model,
            memory: None,
        });
    }
    if let Some(focus) = &asked.compact {
        return compact::sums_up(server, &asked, focus, events, turns, stop).await;
    }
    if !asked.pictures.is_empty() && !asked.sees {
        return told(UNREAD_PICTURES);
    }
    let mut run = Run::new(server, &asked, events, turns, inbox, stop);
    let how = match run.reply().await {
        Ok(reply) => How::Reply(Box::new(reply)),
        Err(Ends::Stopped) => How::Stopped { memory: run.memory },
        Err(Ends::Failed(why)) => How::Failed {
            why,
            memory: run.memory,
        },
    };
    let has_reply = matches!(how, How::Reply(_));
    let links = run.links.unwrap_or_else(|| Links::new(&asked.web_state));
    TurnEnd {
        how,
        web_state: links.kept(asked.said().unwrap_or_default(), has_reply),
        summary: run.summary,
        known: run.known,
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
    inbox: &'a Inbox,
    stop: watch::Receiver<bool>,
    /// How long the engine may take, the waiting for the model not counted.
    limit: Duration,
    /// What the chat keeps of a request that gave no reply.
    memory: Option<Object>,
    summary: Option<Object>,
    known: Option<Object>,
    links: Option<Links>,
}

impl<'a> Run<'a> {
    fn new(
        server: &'a Server,
        asked: &'a TurnAsked,
        events: mpsc::Sender<TurnEvent>,
        turns: Arc<dyn Turns>,
        inbox: &'a Inbox,
        stop: watch::Receiver<bool>,
    ) -> Self {
        Self {
            server,
            asked,
            events: Some(events),
            turns,
            inbox,
            stop,
            limit: Duration::from_secs_f64(start::longest_s(&server.limits)),
            memory: None,
            summary: None,
            known: None,
            links: None,
        }
    }

    fn settings(&self) -> anyhow::Result<Map<String, Value>> {
        let read = reads::small(&self.asked.profile, "config/jarvis", "config.toml");
        let read = match read {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Vec::new(),
            read => read?,
        };
        let read = jarvis_settings::parse(&String::from_utf8(read)?, &self.server.folders);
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
        kept.map(texts).unwrap_or_default()
    }

    /// The user's words that say what this request may do, with those that were added.
    fn said(&self) -> Vec<String> {
        let own = self.asked.said().map(str::to_owned);
        own.into_iter().chain(self.steers()).collect()
    }

    /// The second at which the request began, also before a restart.
    fn began(&self) -> i64 {
        let kept = self.asked.resume.as_ref().and_then(|it| it.get("work"));
        let kept = kept.and_then(|work| work["began"].as_i64());
        kept.unwrap_or_else(|| jiff::Timestamp::now().as_second())
    }

    fn tools(
        &self,
        window: u64,
        began: i64,
        starts: Starts,
        answers: Asked,
    ) -> (Tools, mpsc::UnboundedReceiver<Said>) {
        let (asked, server) = (self.asked, self.server);
        let words = self.said();
        let limits = &server.limits;
        let mut setup = server.setup.clone();
        let own = json!({
            "vision": asked.sees,
            "limits": {"chat": limits.chat, "coding": limits.coding, "shell_s": limits.shell_s},
            "window": window,
            "effort": asked.effort,
            "timezone": asked.timezone,
            "run_id": asked.request,
            "session": asked.session,
            "began": began,
            "web_state": asked.web_state,
            "web_owner": asked.is_owner,
            "sites": asked.sites,
            "chat_site": asked.chat_site,
            "site_link": asked.site_link,
            "chat_went_on": asked.chat_went_on,
            "words": words.join("\n"),
            "log_level": server.log_level,
        });
        if let Value::Object(own) = own {
            setup.extend(own);
        }
        let (says, said) = mpsc::unbounded_channel();
        (Tools::new(starts, setup, Arc::new(answers), says), said)
    }

    /// What the user's words let this request change.
    fn allowed(&self, calls: &Arc<Calls>, records: Arc<Inside>) -> Allowed {
        let asked = self.asked;
        Allowed::new(Given {
            calls: calls.clone(),
            model_s: self.server.model.patience_s(),
            workspace: asked.workspace.clone(),
            records,
            session: is_session(&asked.session).then(|| asked.session.clone()),
            run: asked.request.clone(),
            history: asked.said_before(),
            words: self.said(),
            stop: self.stop.clone(),
        })
    }

    async fn reply(&mut self) -> Result<Replied, Ends> {
        let (asked, server) = (self.asked, self.server);
        let settings = self.settings().map_err(|error| workspace(&error))?;
        let deny = settings["files"]["deny"].as_array().into_iter().flatten();
        let deny = deny.filter_map(|it| Some(it.as_str()?.to_owned()));
        let deny: Vec<_> = deny.collect();
        let boundary = download::boundary(deny.clone());
        let kept = Kept::of(asked, &settings["privacy"]).await;
        let (kept, records) = kept.map_err(|error| workspace(&error.into()))?;
        let prepared = server.programs.engine(asked, deny).await;
        let prepared = prepared.map_err(|error| workspace(&error))?;
        let (told, model_said) = mpsc::unbounded_channel();
        let (waiting, waits) = mpsc::unbounded_channel();
        let turns = Arc::new(Waits {
            turns: self.turns.clone(),
            told: waiting,
            waited: Mutex::default(),
            held: watch::Sender::new(None),
        });
        let calls = Calls::new(server.model.clone(), turns.clone(), told);
        let outside = Arc::new(Outside::new(self.said(), server.filters.clone()));
        // The web is the owner's own: nobody judges where their requests go.
        let judge = Judge::new(calls.clone(), outside.clone());
        let judge = (!asked.is_owner).then(|| Arc::new(judge));
        // The computer is the owner's, and so is what is built on it.
        let filters = Filters::of_work(&outside.off()).filter(|_| !asked.is_owner);
        let purpose = filters.map(|it| Purpose::new(calls.clone(), outside.clone(), it));
        let profile = asked.profile.file_name().unwrap_or_default();
        let key = (
            profile.to_string_lossy().into_owned(),
            asked.session.clone(),
        );
        let meter = server.meters.of(&key.0, asked.is_owner);
        // Commands of an earlier request go on in their engine, so this one goes there, too.
        let found = server.rooms.takes(&key, &prepared).await;
        let taken = Taken::new(&server.rooms, &key);
        let network = if let Some(stays) = &found {
            stays.network.serves(outside.clone(), judge.clone());
            stays.network.clone()
        } else {
            let network = Network::open(
                prepared.shared.path(),
                outside.clone(),
                judge.clone(),
                server.wire.clone(),
                meter.clone(),
                &server.networks,
            );
            Arc::new(network.map_err(|error| workspace(&error.into()))?)
        };
        let is_known = found.is_some();
        let sees = found.as_ref().map_or(&prepared, |stays| &stays.prepared);
        let allowed = Arc::new(self.allowed(&calls, records));
        let actions = Arc::new(Actions::of(&settings["boundaries"]));
        let work = asked.resume.as_ref().and_then(|it| it.get("work"));
        let lookups = &work.unwrap_or(&Value::Null)["lookups"];
        let lookups = Lookups::of(&start::Budgets::of(&server.limits), lookups);
        let lookups = Arc::new(lookups);
        let checks = Decides {
            allowed: allowed.clone(),
            actions: actions.clone(),
            lookups: lookups.clone(),
            network: network.clone(),
            no_command: sees.no_command(),
            rooms: server.rooms.clone(),
            key: key.clone(),
            purpose: purpose.clone(),
        };
        let checks = Checks::new(checks, kept.clone());
        let speaker = Speaker {
            program: "jarvis-engine",
            request: asked.logged.clone(),
            account: asked.account.clone(),
            modules: None,
        };
        let of_tools = Speaker {
            program: TOOLS,
            modules: server.programs.modules(),
            ..speaker.clone()
        };
        let (tools_log, tools_say) =
            ChildLog::new(of_tools).map_err(|error| workspace(&error.into()))?;
        let stays = if let Some(stays) = found {
            stays
        } else {
            let log = ChildLog::new(speaker);
            let (log, said) = log.map_err(|error| workspace(&error.into()))?;
            let engine = prepared.start(said).await;
            let engine = engine.map_err(|error| workspace(&error.into()))?;
            let (room, orders) = Room::new();
            Stays {
                clock: Clock::new(meter, engine.pid),
                engine,
                network,
                prepared,
                log,
                room,
                orders,
            }
        };
        let window = start::window(asked.window);
        let started = self.began();
        let client = client::Client::new(server.wire.clone(), &*server.networks);
        let downloads = Downloads {
            operation: Downloads::tool(),
            kept: kept.clone(),
            allowed: allowed.clone(),
            outside: outside.clone(),
            judge: judge.clone(),
            client: client.keeping(&client::Kept::default()), // With no other request.
            boundary,
            workspace: asked.workspace.clone(),
            held: asked.held.clone(),
        };
        let downloads = Downloading::new(downloads);
        let answers = Asked {
            allowed,
            judge: judge.clone(),
            purpose: purpose.clone(),
        };
        let apps = stays.prepared.shared.path().join(APPS);
        let starts = server.programs.tools(asked, apps, tools_say);
        let (tools, tools_said) = self.tools(window, started, starts, answers);
        let beside = Beside::new(
            tools,
            tools_said,
            Judges {
                web: judge,
                work: purpose.clone(),
            },
            downloads,
            lookups,
            actions,
            kept.clone(),
        );
        let events = self.events.take().ok_or(Ends::Stopped)?;
        let events = Events::new(events, server.shown.clone());
        let with = With {
            events,
            kept,
            checks,
            outside,
            beside,
            beside_it: Showing {
                rooms: server.rooms.clone(),
                key: key.clone(),
                room: stays.room.clone(),
            },
            videos: Watched::new(asked.videos.clone(), asked.workspace.clone()),
            calls: start::Budgets::of(&server.limits).whole("max_tool_calls"),
            stop: self.stop.clone(),
        };
        let reads = Reads::new(asked, &self.steers(), started, with);
        let began = Instant::now();
        let mut talk = Talk {
            inbox: self.inbox,
            stays,
            is_known,
            calls: calls.clone(),
            turns,
            model_said,
            waits,
            stop: self.stop.clone(),
            reads,
            limit: self.limit,
            began,
            leaves: None,
        };
        let said = self.talk(&mut talk, window).await;
        // Only an engine that said how the request ended knows what goes on.
        let goes_on =
            talk.reads.is_over() && !talk.reads.runs.is_empty() && !talk.is_refused().await;
        if goes_on {
            talk.reads.checks.rests();
        } else {
            talk.reads.checks.shut();
        }
        calls.close().await;
        talk.reads.videos.end().await;
        talk.reads.beside.downloads.end().await;
        talk.reads.beside.tools.close().await;
        let Talk {
            stays, mut reads, ..
        } = talk;
        taken.lets_go();
        if goes_on {
            server.rooms.keeps(key.clone(), stays);
        } else {
            // What still ran, as when the engine broke, was cut.
            server.rooms.end(&key.0, Some(&key.1), true);
            rooms::ends(stays).await;
        }
        reads.close().await;
        tools_log.close().await;
        ended(began.elapsed());
        server.rooms.tells(&key, std::mem::take(&mut reads.news));
        let reply = reads.over();
        (self.memory, self.summary, self.known) = (reply.memory, reply.summary, reply.known);
        self.links = Some(reply.links);
        let reply = reply.kept;
        let mut replied = said?;
        // The user hears of it, whatever the model made of it.
        if let Some(says) = purpose.and_then(|purpose| purpose.refusal())
            && !replied.text.contains(says)
        {
            replied.text = format!("{}\n\n{says}", replied.text).trim().to_owned();
        }
        reply.replied(&replied.text, began.elapsed()).await;
        Ok(replied)
    }

    /// Gives the engine the request and answers it until its reply.
    async fn talk(&self, talk: &mut Talk<'_>, window: u64) -> Result<Replied, Ends> {
        let (asked, server) = (self.asked, self.server);
        let budgets = start::Budgets::of(&server.limits);
        let (chat, folded) = asked.chat().map_err(|error| workspace(&error))?;
        if asked.resume.is_none() {
            talk.reads.kept.asked(asked).await;
        }
        talk.reads.begin(&chat, folded).await?;
        let hello = json!({"type": "hello", "versions": [PROTOCOL], "log_level": server.log_level});
        if !talk.is_known {
            talk.write(&hello).await;
        }
        let tools = &mut talk.reads.beside.tools;
        let mut stop = self.stop.clone();
        let said = tokio::select! {
            biased;
            () = is_set(&mut stop) => return Err(Ends::Stopped),
            said = server.described.of(tools, &asked.profile) => {
                said.map_err(|error| workspace(&error))?
            }
        };
        let resumed = self.resumed();
        let steers = self.steers();
        // Words that were added before the engine began stand with the first ones.
        let waiting = steers
            .iter()
            .filter(|_| asked.resume.is_some() && resumed.is_none());
        let key = talk.reads.beside_it.key.clone();
        let mut news = server.rooms.news(&key);
        news.extend(news_of(&asked.words));
        talk.reads.hears_news(&news);
        let shut = talk.stays.prepared.shut.clone();
        let line = Start {
            request: &asked.request,
            logged: &asked.logged,
            session: &asked.session,
            words: std::iter::once(&*asked.words)
                .chain(waiting.map(String::as_str))
                .collect(),
            beside: if resumed.is_some() {
                talk.reads.stood_beside()
            } else {
                talk.reads.stands_beside(asked).await
            },
            pictures: &asked.pictures,
            effort: start::starts_at(&asked.effort, !asked.pictures.is_empty()),
            timezone: &asked.timezone,
            window,
            sees: asked.sees,
            shell_s: server.limits.shell_s,
            chat: &chat,
            known: &asked.known,
            compact: None,
            shut: &shut,
            // Without room no command goes on, also none that only takes too long.
            background_s: (server.rooms.has_room(&key)).then_some(if asked.is_owner {
                OWNER_S
            } else {
                TESTER_S
            }),
            news,
            resume: resumed,
        };
        let line = line.line(&budgets, &said);
        talk.write(&line).await;
        talk.until_reply().await
    }
}

/// The texts of a list, if it is one.
fn texts(list: &Value) -> Vec<String> {
    let list = list.as_array().into_iter().flatten();
    list.filter_map(|it| Some(it.as_str()?.to_owned()))
        .collect()
}

fn ended(took: Duration) {
    let words = "The engine is done with a request";
    Log::new(Level::Info, "sandbox.ended", words)
        .took(took)
        .write();
}

/// What is heard beside the lines of the engine.
enum Heard {
    Model(calls::Told),
    Waits(Option<usize>),
    /// The answer to a question of the engine.
    Check(String, Value),
    /// What was said of a call that is about to send something.
    Judged(String, Option<Refusal>),
    Watched(Value),
    Tools(Said),
    Fetched(Done),
    /// What was built is refused.
    Refused,
}

/// The next of them. Whoever stops waiting for it loses nothing.
async fn hears(
    reads: &mut Reads,
    model: &mut mpsc::UnboundedReceiver<calls::Told>,
    waits: &mut mpsc::UnboundedReceiver<Option<usize>>,
) -> Heard {
    let (refused, is_told) = (reads.checks.refused(), reads.is_refused);
    tokio::select! {
        biased;
        () = refused, if !is_told => Heard::Refused,
        Some(told) = model.recv() => Heard::Model(told),
        Some(ahead) = waits.recv() => Heard::Waits(ahead),
        Some((question, answer)) = reads.checks.next() => Heard::Check(question, answer),
        Some(said) = reads.beside.said.recv() => Heard::Tools(said),
        Some((number, refused)) = reads.beside.answers.recv() => Heard::Judged(number, refused),
        done = reads.beside.downloads.next() => Heard::Fetched(done),
        answer = reads.videos.next() => Heard::Watched(answer),
    }
}

/// A request while the engine works on it.
struct Talk<'a> {
    inbox: &'a Inbox,
    stays: Stays,
    /// The engine had a request before.
    is_known: bool,
    calls: Arc<Calls>,
    turns: Arc<Waits>,
    model_said: mpsc::UnboundedReceiver<calls::Told>,
    waits: mpsc::UnboundedReceiver<Option<usize>>,
    stop: watch::Receiver<bool>,
    reads: Reads,
    limit: Duration,
    began: Instant,
    /// Until when it is heard, once it did not take a line.
    leaves: Option<Instant>,
}

impl Talk<'_> {
    /// Sends a line. An engine that does not take it is ended, once it could say what it had begun to.
    async fn write(&mut self, line: &Value) {
        let line = format!("{line}\n");
        if self
            .stays
            .engine
            .input
            .write(line.as_bytes())
            .await
            .is_err()
        {
            self.leaves
                .get_or_insert_with(|| Instant::now() + LAST_WORDS);
        }
    }

    /// Whether what was built is refused, once all of it was looked at: commands go on for hours after the
    /// request, where nobody looks at them. Without an answer they go on.
    async fn is_refused(&mut self) -> bool {
        let stands = self.reads.checks.stands();
        tokio::pin!(stands);
        let late = tokio::time::sleep(LAST_LOOK);
        tokio::pin!(late);
        loop {
            tokio::select! {
                stands = &mut stands => return matches!(stands, Standing::Refused(_)),
                () = &mut late => return false,
                // What a look used of the model counts as well.
                Some(told) = self.model_said.recv() => drop(self.reads.answered(told).await),
            }
        }
    }

    async fn until_reply(&mut self) -> Result<Replied, Ends> {
        let said = self.lines().await;
        if said.is_err() && !self.reads.is_over() && *self.stop.borrow() {
            self.last_words().await;
        }
        self.told(said?).await
    }

    /// When the request is out of time. Waiting for the model and for a video is not its own.
    fn late(&self) -> Instant {
        self.began + self.limit + self.turns.waited() + self.reads.videos.spent()
    }

    async fn lines(&mut self) -> Result<Finished, Ends> {
        let turns = self.turns.clone();
        let held = turns.is_held_too_long();
        tokio::pin!(held);
        let mut looks = tokio::time::interval(LOOKS);
        let mut stop = self.stop.clone();
        self.inbox.read();
        loop {
            let limit = self.late();
            let ends = self.leaves.map_or(limit, |leaves| leaves.min(limit));
            self.stays.engine.output.until(ends);
            tokio::select! {
                biased;
                () = is_set(&mut stop) => return Err(Ends::Stopped),
                () = &mut held => return Err(Ends::Failed(Why::Model)),
                heard = hears(&mut self.reads, &mut self.model_said, &mut self.waits) => {
                    self.hear(heard).await?;
                }
                steers = self.inbox.next() => {
                    for steer in steers {
                        self.reads.adds(steer.text);
                    }
                    self.says().await;
                }
                Some(order) = self.stays.orders.recv() => self.orders(order).await,
                line = self.stays.engine.output.next() => {
                    let line = match line {
                        Ok(Some(line)) => line,
                        Err(Cut::TooLong) => return Err(Ends::Failed(Why::Workspace)),
                        Ok(None) | Err(Cut::Silent | Cut::Late | Cut::Lost) => {
                            return Err(Ends::Failed(Why::Model));
                        }
                    };
                    if let Some(finished) = self.reads.line(&line, &self.calls, false).await? {
                        return Ok(finished);
                    }
                    self.says().await;
                }
                _ = looks.tick() => self.reads.progress(self.calls.written()).await?,
            }
        }
    }

    /// Does what follows from something that was heard beside the engine. The word of the tools on all
    /// of their work, if it was that.
    async fn hear(&mut self, heard: Heard) -> Result<Option<Option<Object>>, Ends> {
        let mut finished = None;
        match heard {
            Heard::Model(told) => {
                let line = self.reads.answered(told).await?;
                self.reads.says.extend(line);
            }
            Heard::Waits(ahead) => self.reads.events.tell(TurnEvent::ModelWait(ahead)).await?,
            Heard::Check(question, answer) => self.reads.checked(&question, answer),
            Heard::Judged(number, refused) => self.reads.judged(&number, refused).await?,
            Heard::Watched(answer) => self.reads.beside.tools.watched(answer),
            Heard::Tools(said) => finished = self.reads.tools_said(said).await?,
            Heard::Fetched(done) => self.reads.fetched(done).await?,
            Heard::Refused => self.reads.refuses(),
        }
        self.says().await;
        Ok(finished)
    }

    /// The reply, with what the tools beside the engine say of their work.
    async fn told(&mut self, mut finished: Finished) -> Result<Replied, Ends> {
        if !self.reads.asks_the_tools(&mut finished).await {
            return self.reads.replied(finished, None).await;
        }
        let turns = self.turns.clone();
        let (began, waited) = (Instant::now(), turns.waited());
        let held = turns.is_held_too_long();
        tokio::pin!(held);
        let mut looks = tokio::time::interval(LOOKS);
        let mut stop = self.stop.clone();
        let said = loop {
            tokio::select! {
                biased;
                () = is_set(&mut stop) => return Err(Ends::Stopped),
                () = &mut held => return Err(Ends::Failed(Why::Model)),
                heard = hears(&mut self.reads, &mut self.model_said, &mut self.waits) => {
                    if let Some(said) = self.hear(heard).await? {
                        break said;
                    }
                }
                _ = looks.tick() => {
                    if began.elapsed() > FINISHES + turns.waited().saturating_sub(waited) {
                        break None;
                    }
                }
            }
        };
        if said.is_none() {
            self.reads.nobody_knows(&mut finished);
        }
        self.reads.replied(finished, said).await
    }

    /// Ends commands that run beside the chat, for whoever asks on the page.
    async fn orders(&mut self, order: Order) {
        let ids = match order {
            Order::Stop(id) => vec![id],
            Order::End => self.reads.runs.iter().map(|task| task.id.clone()).collect(),
            Order::Leave(_) => return, // An account has one request at a time.
        };
        for id in ids {
            self.write(&json!({"type": "stop_task", "id": id})).await;
        }
    }

    /// Sends what the line just read is answered with.
    async fn says(&mut self) {
        for line in std::mem::take(&mut self.reads.says) {
            self.write(&line).await;
        }
    }

    /// Has the engine end its commands, and takes what it says was done.
    async fn last_words(&mut self) {
        if self.reads.runs.is_empty() {
            self.reads.checks.shut();
        } else {
            self.reads.checks.rests();
        }
        self.reads.beside.stop();
        let stop = json!({"type": "stop", "request": self.reads.request});
        self.stays.engine.output.until(Instant::now() + LAST_WORDS);
        self.write(&stop).await;
        let words = async {
            loop {
                tokio::select! {
                    biased;
                    heard = hears(&mut self.reads, &mut self.model_said, &mut self.waits) => {
                        if self.hear(heard).await.is_err() {
                            return;
                        }
                    }
                    line = self.stays.engine.output.next() => {
                        let Ok(Some(line)) = line else {
                            return;
                        };
                        let said = self.reads.line(&line, &self.calls, true).await;
                        if !matches!(said, Ok(None)) {
                            return;
                        }
                        self.says().await;
                    }
                }
            }
        };
        let _ = timeout(LAST_WORDS, words).await;
    }
}

#[cfg(test)]
mod tests;
