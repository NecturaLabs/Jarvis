//! The life of a request: how it starts, what becomes of it, and what starts after it. The work
//! itself is asked for (`turn`).
//!
//! Everything that decides whether a request may start is here: the line, the queues and the runs.
//! `docs/adr/0070-the-web-server-moves-to-rust.md` says who may wait for whom.

use std::{
    collections::HashMap,
    fs::File,
    io,
    path::{Path, PathBuf},
    pin::Pin,
    sync::{Arc, Mutex, MutexGuard, PoisonError, Weak, atomic::Ordering},
    time::Duration,
};

use jarvis_accounts::site::is_closed;
use jarvis_contracts::{Json, LIMITS, TEXTS};
use jarvis_model::spent::Spent;
use jarvis_program::log::{Event, Level, Outcome};
use rustix::fs::{FlockOperation, Mode, OFlags, flock};
use serde::Deserialize as _;
use serde_json::{Map, Value, json, value::RawValue};
use tokio::{
    sync::watch,
    task::block_in_place,
    time::{Instant, sleep, timeout},
};

use super::{
    early,
    engine::Engines,
    feed::Page,
    inbox::Steer,
    line::{self, Line, Manner, Refused, Ticket, Told},
    queue::{Kind, Queued, Queues, request_words},
    run::{self, Meta, New, Owner, Run},
    titles::Titles,
    turn::{Asked, Cost, Hears, Message, Over, Title, Work},
};
use crate::{
    engine::rooms::{Hears as HearsTasks, Key, Why},
    link::{Link, Question},
    store::{
        access::Access,
        chats::{Files, new_session},
        hex, random,
        usage::Usage,
    },
    words::plain_line,
};

const SAID: Json = TEXTS.at("run");
const MAINTENANCE: &str = TEXTS.at("service").at("maintenance").words();
const ATTACHED: &str = TEXTS.at("attachment").at("line").words();
const LONGEST_TITLE: usize = LIMITS.at("chat").at("title_characters").whole();
/// Turns that a chat begins by itself, one after another, before it waits for its user.
const MOST_ALONE: u32 = LIMITS.at("command").at("turns_alone").whole() as u32;
/// How often it is asked whether the account may still use the service.
const CHECK: Duration = Duration::from_millis(250);
/// So long an account goes on that cannot be looked up.
const UNREAD: Duration = Duration::from_secs(10);
/// How long a page waits for the message that its chat's queue is starting.
const STARTING: Duration = Duration::from_secs(5);
/// How long a restart waits for what it cuts.
const LAST_WORDS: Duration = Duration::from_secs(20);
/// How soon a cut request is tried again that cannot go on now, and how often when nobody else is
/// before it.
const AGAIN: Duration = Duration::from_millis(500);
const TRIES: usize = 120;
/// How long the end of the Python server may take to be known here once a socket of its broke.
const GONE: Duration = Duration::from_secs(1);

/// A message as its page or its queue sends it.
#[derive(Default)]
pub struct Send {
    pub profile: String,
    /// The browser session that sent it, or "".
    pub session: String,
    pub request: String,
    /// Its chat, which may be a new one unless it `is_known`: then a page named it, and hears that it
    /// is gone.
    pub chat: String,
    pub is_known: bool,
    pub words: String,
    /// The recording it was spoken in, or "".
    pub clip: String,
    pub images: Vec<String>,
    pub speak: bool,
    pub opus: bool,
    pub effort: String,
    /// Where the user is, or "" for where this computer is.
    pub timezone: String,
    pub web_owner: bool,
    /// What it was in the queue.
    pub queued: Option<Queued>,
}

/// Why a request did not start.
pub enum NotStarted {
    Refused(Refused),
    Failed(anyhow::Error),
}

/// A request that is being let in: its run, and the page that follows it from its first event.
type Starting =
    Pin<Box<dyn Future<Output = Result<(Arc<Run>, Page), NotStarted>> + std::marker::Send>>;

/// One request on its way through the program.
struct Drive {
    ticket: Ticket,
    /// The account's folder of runs, which no other server may use meanwhile.
    lease: Lease,
    send: Send,
    /// Its file has it. A command needs none.
    is_saved: bool,
    hear: Hear,
    /// A restart cut it.
    goes_on: bool,
}

/// What is done with a request's events.
struct Hear {
    life: Arc<Life>,
    run: Arc<Run>,
    meta: Meta,
}

impl Hears for Hear {
    fn event(&mut self, kind: &str, values: Map<String, Value>) {
        self.run.make(kind, values);
        if kind == "steered" {
            // The reply may be saved with them before there is another checkpoint.
            self.meta.took = self.run.inbox.taken();
            block_in_place(|| self.run.save(&self.meta));
        }
    }

    async fn checkpoint(&mut self, state: Box<RawValue>) {
        self.meta.checkpoint = Some(state);
        self.meta.took = self.run.inbox.taken();
        self.meta.in_checkpoint = self.meta.took.len();
        block_in_place(|| {
            if !self.run.save(&self.meta) {
                return;
            }
            let new = self.run.inbox.saved();
            if !new.is_empty() {
                self.life.queues.let_go(&self.run.profile, &new);
            }
        });
    }

    fn title(&mut self, title: Title) {
        let run = &self.run;
        let whose = (&*run.profile, &*run.request, &*run.session);
        self.life.name(whose, title);
    }

    fn cut(&mut self) {
        block_in_place(|| self.run.suspend());
    }
}

/// What a restart or a crash cut of an account, and its place in the line for the first of it.
pub struct Cut {
    profile: String,
    files: Vec<PathBuf>,
    place: Option<Ticket>,
}

/// Why a cut request does not go on now.
enum NotYet {
    /// Another one of the account is before it, here or in another program.
    Refused(Refused),
    Failed,
}

impl<E: Into<anyhow::Error>> From<E> for NotYet {
    fn from(_: E) -> Self {
        Self::Failed
    }
}

/// A reply that is made. It may still be spoken.
struct Done {
    over: Over,
    work: Work,
    waited: Duration,
}

/// How a request ends that no worker has said the end of.
enum Ends {
    /// Before its turn. The chat may keep it.
    Stopped {
        is_kept: bool,
    },
    Refused(&'static str),
    /// It may use no more for now, as these words say.
    Limited(String),
    Broken,
}

pub struct Life {
    pub line: Arc<Line>,
    pub queues: Queues,
    link: Arc<Link>,
    access: Arc<Access>,
    /// Since when that cannot be read, and when it was tried last.
    unread: Mutex<Option<(Instant, Instant)>>,
    chats: Arc<Files>,
    usage: Arc<Usage>,
    maintenance: PathBuf,
    /// The service's state folder.
    root: PathBuf,
    runs: Mutex<HashMap<String, Arc<Run>>>,
    pub(super) titles: Titles,
    pub engines: Engines,
    /// The requests that are not done with, for the end.
    under_way: watch::Sender<usize>,
    /// How each chat was asked last: a turn that begins by itself is made the same way.
    asked: Mutex<HashMap<Key, (String, Queued)>>,
    /// How many turns in a row began by themselves, by chat.
    alone: Mutex<HashMap<(String, String), u32>>,
}

/// Hears what commands beside the chats have to tell.
struct Ears(Weak<Life>);

impl HearsTasks for Ears {
    fn news(&self, of: &Key, news: Vec<String>) {
        if let Some(life) = self.0.upgrade() {
            life.wakes(of, news);
        }
    }

    fn ends(&self, profile: &str) -> Option<Why> {
        let Some(life) = self.0.upgrade() else {
            return Some(Why::Closed); // The server stops.
        };
        if !life.approved(profile) {
            return Some(Why::Revoked);
        }
        // An owner who cannot be looked up now is not turned out for that.
        let is_closed =
            is_closed(&life.maintenance) && !life.access.is_owner(profile).unwrap_or(true);
        is_closed.then_some(Why::Closed)
    }
}

/// The stores that a request's life asks.
pub struct Stores {
    pub access: Arc<Access>,
    pub chats: Arc<Files>,
    pub usage: Arc<Usage>,
    pub maintenance: PathBuf,
}

fn lock<T>(kept: &Mutex<T>) -> MutexGuard<'_, T> {
    kept.lock().unwrap_or_else(PoisonError::into_inner)
}

pub fn new_id() -> anyhow::Result<String> {
    Ok(hex(&random::<16>()?))
}

/// A chat's name until it has a better one: its first words, unless they hold a secret.
pub fn first_title(words: &str) -> String {
    let new = TEXTS.at("chats").at("new").words();
    // Files say what a chat is about only where there are no words.
    let (opens, closes) = ATTACHED.split_once("{path}").unwrap_or_default();
    let named = |line: &str| {
        let path = line.strip_prefix(opens)?.strip_suffix(closes)?;
        Some(path.rsplit('/').next()?.to_owned())
    };
    let own: Vec<_> = words
        .split('\n')
        .filter(|line| named(line).is_none())
        .collect();
    let mut own = own.join("\n");
    if crate::words::strip(&own).is_empty() {
        own = words
            .split('\n')
            .filter_map(named)
            .collect::<Vec<_>>()
            .join(", ");
    }
    let spaced: String = own
        .chars()
        .map(|letter| {
            if crate::words::is_space(letter) && letter != '\n' {
                ' '
            } else {
                letter
            }
        })
        .collect();
    let seen: String = jarvis_secrets::visible(&spaced)
        .chars()
        .filter(|letter| *letter == '\n' || !crate::words::is_format(*letter))
        .collect();
    let line = plain_line(&jarvis_secrets::masked(&seen));
    if line.contains(jarvis_secrets::MARK) {
        return new.to_owned();
    }
    let title: String = line.chars().take(LONGEST_TITLE).collect();
    match title.trim_end() {
        "" => new.to_owned(),
        title => title.to_owned(),
    }
}

impl Life {
    pub fn new(link: Arc<Link>, stores: Stores, slots: usize, engines: Engines) -> Arc<Self> {
        let root = stores.chats.profiles.parent().unwrap_or(Path::new("/"));
        let profiles = stores.chats.profiles.clone();
        let life = Arc::new(Self {
            asked: Mutex::default(),
            alone: Mutex::default(),
            line: Line::new(slots),
            engines,
            queues: Queues::new(root.to_owned()),
            link,
            root: root.to_owned(),
            access: stores.access,
            unread: Mutex::default(),
            chats: stores.chats,
            usage: stores.usage,
            maintenance: stores.maintenance,
            runs: Mutex::default(),
            titles: Titles::default(),
            under_way: watch::channel(0).0,
        });
        let ears = Box::new(Ears(Arc::downgrade(&life)));
        life.engines.rooms.begins(&profiles, ears);
        life
    }

    /// Goes on by itself, for what a command beside the chat has to tell. After so many turns in a row it
    /// waits for the user.
    fn wakes(self: &Arc<Self>, of: &Key, news: Vec<String>) {
        let Some((chat, item)) = lock(&self.asked).get(of).cloned() else {
            return self.engines.rooms.waits(of, news);
        };
        let profile = &of.0;
        let Ok(new) = Queued::new(String::new()) else {
            return self.engines.rooms.waits(of, news);
        };
        let item = Queued {
            id: new.id,
            at: new.at,
            ..item
        };
        if self.queues.tells(profile, &chat, item, &news).is_err() {
            return self.engines.rooms.waits(of, news);
        }
        let count = lock(&self.alone)
            .get(&(profile.clone(), chat.clone()))
            .copied();
        if count.unwrap_or(0) >= MOST_ALONE {
            return self.queues.hold(profile, &chat, true);
        }
        let (life, profile) = (Arc::clone(self), profile.clone());
        tokio::spawn(async move { life.start_next(&profile, Some(&chat)).await });
    }

    /// Notes how a chat was asked, and what a message of the user takes along.
    fn hears(&self, send: &Send, session: &str) {
        let of = (send.profile.clone(), session.to_owned());
        let chat = (send.profile.clone(), send.chat.clone());
        if send
            .queued
            .as_ref()
            .is_some_and(|item| item.kind == Kind::Woken)
        {
            *lock(&self.alone).entry(chat).or_default() += 1;
        } else {
            lock(&self.alone).remove(&chat);
            let news = self.queues.take_news(&send.profile, &send.chat);
            if !news.is_empty() {
                self.engines.rooms.waits(&of, news);
            }
        }
        let item = Queued {
            effort: send.effort.clone(),
            timezone: send.timezone.clone(),
            web_owner: send.web_owner,
            session: send.session.clone(),
            ..Queued::default()
        };
        // A chat whose first request came to nothing has a new conversation now. Nothing shows the old one,
        // so its commands end.
        let mut asked = lock(&self.asked);
        let old = |key: &Key, (chat, _): &mut (String, Queued)| {
            key.0 == send.profile && *chat == send.chat && key.1 != session
        };
        let gone: Vec<_> = asked.extract_if(old).collect();
        asked.insert(of, (send.chat.clone(), item));
        drop(asked);
        for ((profile, session), _) in gone {
            self.engines.rooms.end(&profile, Some(&session), false);
        }
    }

    /// Which engine has the commands beside a chat.
    fn key(&self, profile: &str, chat: &str) -> Option<Key> {
        // The first request of a new chat runs before the chat is kept.
        let asked = lock(&self.asked);
        let of = |(key, (of, _)): &(&Key, &(String, Queued))| key.0 == profile && of == chat;
        if let Some((key, _)) = asked.iter().find(of) {
            return Some(key.clone());
        }
        drop(asked);
        let known = self.chats.of(profile).begins(chat).ok()??;
        Some((profile.to_owned(), known.1))
    }

    /// Ends a command beside a chat. Whether it ran.
    pub fn stop_task(&self, profile: &str, chat: &str, id: &str) -> bool {
        let key = self.key(profile, chat);
        key.is_some_and(|key| self.engines.rooms.stop(&key, id))
    }

    /// Ends what goes on beside a chat that is deleted.
    pub fn forget_tasks(&self, profile: &str, chat: &str) {
        if let Some(key) = self.key(profile, chat) {
            self.engines.rooms.end(profile, Some(&key.1), false);
            lock(&self.asked).remove(&key);
        }
    }

    /// The account's request that is worked on, in `chat` when one is named.
    pub fn run_of(&self, profile: &str, chat: Option<&str>) -> Option<Arc<Run>> {
        let run = lock(&self.runs).get(profile).cloned()?;
        let is_there = run.is_going() && chat.is_none_or(|chat| run.chat == chat);
        is_there.then_some(run)
    }

    /// The account's request that runs, or that just ended: what it leaves for its chat's queue may
    /// not be there yet.
    fn is_about(&self, profile: &str) -> Option<Arc<Run>> {
        let run = lock(&self.runs).get(profile).cloned()?;
        (run.is_going() || !run.is_settled.load(Ordering::Acquire)).then_some(run)
    }

    /// The service's state folder.
    pub fn root(&self) -> &Path {
        &self.root
    }

    /// Adds words to a request, from the browser session that sent it, while someone may still reach
    /// it. They wait elsewhere when this is false. A crash loses none of them.
    pub fn adds(&self, run: &Run, item: &Queued) -> bool {
        let is_reached = !run.is_command
            && run.session == item.session
            && self.line.goes_on(&run.profile, &run.request);
        if !is_reached {
            return false;
        }
        self.queues.lend(&run.profile, &run.chat, item.clone());
        let is_added = run.inbox.add(Steer {
            id: item.id.clone(),
            text: item.text.clone(),
        });
        if !is_added {
            let id = std::slice::from_ref(&item.id);
            self.queues.let_go(&run.profile, id);
        }
        is_added
    }

    /// The run in a chat, waiting a moment for the one its queue is starting or that a restart cut, and
    /// until one that ended has left what it did not get done.
    pub async fn expected(&self, profile: &str, chat: &str) -> Option<Arc<Run>> {
        let end = Instant::now() + STARTING;
        loop {
            let run = self.run_of(profile, Some(chat));
            let ends = || {
                let run = self.is_about(profile);
                run.is_some_and(|run| run.chat == chat)
            };
            let may_come = !self.line.is_draining()
                && self.run_of(profile, None).is_none()
                && (ends()
                    || self.queues.expects(profile, chat)
                    || self.line.is_for(profile, chat));
            if run.is_some() || !may_come || Instant::now() >= end {
                // It may have started since the look before.
                return run.or_else(|| self.run_of(profile, Some(chat)));
            }
            sleep(Duration::from_millis(20)).await;
        }
    }

    /// What of an account's chats is only here: those whose messages all wait, and the one that runs.
    pub fn unsaved(&self, profile: &str) -> Value {
        let titled = |run: &Run| match run.feed.title() {
            title if title.is_empty() => first_title(run.feed.words()),
            title => title,
        };
        let waiting = self.queues.waiting(profile);
        let waiting = waiting.into_iter().map(|(chat, first, count)| {
            let run = self.is_about(profile).filter(|run| run.chat == chat);
            let title = run.map_or_else(|| first_title(&first.text), |run| titled(&run));
            json!({"id": chat, "title": title, "waiting": count})
        });
        let running = self.is_about(profile);
        json!({
            "waiting": waiting.collect::<Value>(),
            "running": running.map(|run| {
                json!({"id": run.chat, "title": titled(&run), "running": true})
            }),
        })
    }

    /// What runs and waits in a chat. A message between the two is waited for until it runs.
    pub async fn going_on(&self, profile: &str, chat: &str) -> Value {
        let mut run = self.run_of(profile, Some(chat));
        let mut queue = block_in_place(|| self.queues.view(profile, chat));
        if run.is_none() && queue["items"].as_array().is_none_or(Vec::is_empty) {
            run = self.expected(profile, chat).await;
            queue = block_in_place(|| self.queues.view(profile, chat));
        }
        let key = block_in_place(|| self.key(profile, chat));
        let tasks = key.map(|key| block_in_place(|| self.engines.rooms.of(&key)));
        let (tasks, cut) = tasks.unwrap_or_default();
        json!({
            "tasks": tasks,
            "cut_tasks": cut,
            "running": run.as_ref().map(|run| run.feed.info()),
            "steers": run.map(|run| run.steers()).unwrap_or_default(),
            "queue": queue,
        })
    }

    pub(super) async fn work(&self, asked: &Asked<'_>) -> io::Result<Work> {
        Work::begin(self.link.follow(Question::Work).await?, asked).await
    }

    pub fn approved(&self, profile: &str) -> bool {
        let found = self.access.approved(profile);
        let mut unread = self.unread.lock().unwrap_or_else(PoisonError::into_inner);
        if let Ok(is_approved) = found {
            *unread = None;
            return is_approved;
        }
        // An account that cannot be looked up now is not turned out for that at once.
        let now = Instant::now();
        let (since, last) = unread.get_or_insert((now, now));
        if now.duration_since(*last) > UNREAD {
            *since = now; // nobody asked in between, so nothing says that it lasted
        }
        *last = now;
        now.duration_since(*since) < UNREAD
    }

    /// Ends once an account may not ask any more.
    pub async fn revoked(&self, account: &str) {
        while block_in_place(|| self.approved(account)) {
            sleep(CHECK).await;
        }
    }

    /// Lets a request in and starts it. The page that sent it follows from before its first event.
    ///
    /// Not an `async fn`: what starts after a request is started by the task of that one.
    pub fn start(self: &Arc<Self>, send: Send) -> Starting {
        let life = Arc::clone(self);
        Box::pin(async move {
            let asked = line::Asked {
                profile: send.profile.clone(),
                request: send.request.clone(),
                session: send.session.clone(),
                chat: send.chat.clone(),
            };
            let ticket = life.line.admit(asked, true).await;
            let folder = run::folder(&life.root, &send.profile);
            if block_in_place(|| early::take(&folder, &send.request)) {
                return Err(NotStarted::Refused(Refused::Stopped));
            }
            let ticket = ticket.map_err(NotStarted::Refused)?;
            let begun = block_in_place(|| life.begin(ticket, send));
            let drive = begun?;
            let run = Arc::clone(&drive.hear.run);
            let page = run.feed.follow(0);
            if let Some(item) = &drive.send.queued {
                let (profile, chat) = (&run.profile, &run.chat);
                block_in_place(|| {
                    let (request, item) = (&run.request, item.clone());
                    life.queues.began(profile, request, item, drive.is_saved);
                });
                run.tell("queue", life.queues.view(profile, chat));
            }
            life.launch(drive);
            Ok((run, page))
        })
    }

    fn begin(self: &Arc<Self>, ticket: Ticket, send: Send) -> Result<Drive, NotStarted> {
        let folder = run::folder(&self.root, &send.profile);
        let lease = lease(&folder).map_err(|error| {
            if error.kind() == io::ErrorKind::WouldBlock {
                NotStarted::Refused(Refused::Busy)
            } else {
                NotStarted::Failed(error.into())
            }
        })?;
        self.queues.hold(&send.profile, &send.chat, false);
        let (display, prompt) = request_words(&send.words, send.images.len());
        let known = self.chats.of(&send.profile).begins(&send.chat);
        let known = known.map_err(NotStarted::Failed)?;
        let existing = known.is_some();
        let (title, session) = match known {
            Some(known) => known,
            None => (
                first_title(&display),
                new_session().map_err(NotStarted::Failed)?,
            ),
        };
        self.hears(&send, &session);
        let queued = send.queued.as_ref().map(|item| json!(item));
        let meta = Meta::new(New {
            chat: send.chat.clone(),
            request: send.request.clone(),
            display,
            prompt,
            effort: send.effort.clone(),
            timezone: send.timezone.clone(),
            web_owner: send.web_owner,
            session,
            title,
            existing,
            images: send.images.clone(),
            queued,
        });
        let is_command = send
            .queued
            .as_ref()
            .is_some_and(|item| item.kind == Kind::Compact);
        let owner = Owner {
            profile: send.profile.clone(),
            session: send.session.clone(),
            is_command,
        };
        // A command is never gone on with, even after an abrupt restart.
        let file = (!is_command).then(|| run::file_of(&folder, &meta));
        let run = Run::new(owner, &meta, file);
        let is_saved = run.save(&meta) || is_command;
        let life = Arc::clone(self);
        Ok(Drive {
            ticket,
            lease,
            send,
            is_saved,
            hear: Hear { life, run, meta },
            goes_on: false,
        })
    }

    fn launch(self: &Arc<Self>, drive: Drive) {
        let run = Arc::clone(&drive.hear.run);
        lock(&self.runs).insert(run.profile.clone(), run);
        self.under_way.send_modify(|count| *count += 1);
        let life = Arc::clone(self);
        tokio::spawn(async move {
            life.drive(drive).await;
            life.under_way.send_modify(|count| *count -= 1);
        });
    }

    /// Takes a request to its end, whoever follows it. Once its turn at the model is over, what waits
    /// in its chat may start, while this one is still spoken.
    async fn drive(self: &Arc<Self>, drive: Drive) {
        let (run, stop) = (Arc::clone(&drive.hear.run), drive.ticket.stop.clone());
        let ends_when_revoked = async {
            self.revoked(&run.profile).await;
            stop.set();
            std::future::pending::<()>().await;
        };
        let lives = async {
            if let Some((work, mut hear)) = self.answer(drive).await {
                // Its sound is all that is missing when this breaks.
                let _ = work.rest(&stop, &mut hear).await;
            }
        };
        tokio::select! {
            () = lives => {}
            () = ends_when_revoked => {}
        }
        let mut runs = lock(&self.runs);
        let is_last = |now: &Arc<Run>| Arc::ptr_eq(now, &run);
        if runs.get(&run.profile).is_some_and(is_last) {
            runs.remove(&run.profile);
        }
        drop(runs);
        block_in_place(|| run.close());
    }

    /// Works on a request until its reply is made, and starts what comes next. What is left is its
    /// sound.
    async fn answer(self: &Arc<Self>, mut drive: Drive) -> Option<(Work, Hear)> {
        let began = Instant::now();
        let run = Arc::clone(&drive.hear.run);
        let done = self.work_on(&mut drive).await;
        let (mut failed, mut waited, mut timings, mut rest) = (String::new(), None, None, None);
        if drive.ticket.told().cut {
            block_in_place(|| run.suspend()); // the drain may not have come to it yet
        } else if done.is_err() {
            drive.ticket.ends(); // the page's next message may come as soon as it hears of the end
        }
        match done {
            Ok(done) => {
                block_in_place(|| self.count(&run.profile, &run.request, done.over.cost));
                failed = done.over.failed;
                timings = done.over.timings;
                waited = Some(done.waited);
                rest = Some(done.work);
            }
            Err(Ends::Stopped { is_kept: true }) => run.tell("stopped", json!({"saved": true})),
            Err(Ends::Stopped { is_kept: false }) => run.tell("stopped", json!({})),
            Err(Ends::Refused(words)) => run.tell("error", json!({"error": words})),
            Err(Ends::Limited(words)) => run.tell("error", json!({"error": words})),
            Err(Ends::Broken) => {
                if timeout(GONE, self.link.ended()).await.is_ok() {
                    // The Python server is gone, and this program with it: the next start goes on.
                    run.suspend();
                    return None;
                }
                "OSError".clone_into(&mut failed);
                run.tell("error", json!({"error": MAINTENANCE}));
            }
        }
        let told = drive.ticket.told();
        run.inbox.close();
        let is_gone = block_in_place(|| {
            // What it leaves is in the queue's file before its own goes.
            let is_gone = self.leaves(&run, &drive.send, &drive.hear.meta, told);
            if !told.cut {
                run.is_not_to_go_on();
            }
            is_gone
        });
        log_end(&run, told.cut, &failed, (began, waited), timings.as_ref());
        let Drive {
            ticket,
            lease,
            hear,
            ..
        } = drive;
        block_in_place(|| {
            let is_all = told.cut || !self.approved(&run.profile);
            let chat = (!is_all).then_some(&*hear.meta.session);
            // Who only signed out has the chat still. What its commands have to tell waits there.
            if is_all || is_gone && !told.signed_out {
                self.engines.rooms.end(&run.profile, chat, told.cut);
            }
        });
        drop(lease);
        drop(ticket); // the account's next request may start
        self.go_on(&run, told, is_gone).await;
        run.is_settled.store(true, Ordering::Release);
        rest.map(|work| (work, hear))
    }

    async fn work_on(self: &Arc<Self>, drive: &mut Drive) -> Result<Done, Ends> {
        let Drive {
            ticket,
            send,
            hear,
            goes_on,
            ..
        } = drive;
        let (run, ticket, goes_on) = (Arc::clone(&hear.run), &*ticket, *goes_on);
        if goes_on {
            let worked = hear.meta.worked();
            let worked = worked.unwrap_or_else(|| crate::store::clock() - hear.meta.started_at);
            #[expect(clippy::cast_possible_truncation, reason = "whole seconds")]
            run.tell("resumed", json!({"after_s": worked.round() as i64}));
        }
        let (came, mut told) = (Instant::now(), 0);
        let place = |place| {
            if place != told {
                told = place;
                run.tell("queued", json!({"place": place}));
            }
        };
        let seated = ticket.seat(place).await;
        let waited = came.elapsed();
        let meta = hear.meta.raw().map_err(|_| Ends::Broken)?;
        let file = run::file_of(&run::folder(&self.root, &run.profile), &hear.meta);
        let events = run::events_of(&file);
        let is_kept = !run.is_command;
        let message = Message {
            profile: &run.profile,
            meta: &meta,
            known: hear.meta.existing || send.is_known,
            words: &send.words,
            clip: &send.clip,
            speak: send.speak,
            opus: send.opus,
            waited_s: waited.as_secs_f64(),
            file: is_kept.then_some(&*file),
            events: is_kept.then_some(&*events),
            seq: run.ended().1,
            goes_on,
        };
        if seated.is_err() {
            // Before its place in the line is another's.
            let how = ticket.told();
            let is_kept = how.asked && is_kept && self.keep(message, how.replaced).await?;
            return Err(Ends::Stopped { is_kept });
        }
        let line = "An answer to a message begins";
        Event::new(Level::Info, "web.run.started", line)
            .request(&run.request)
            .code("account", &run.profile)
            .count("waited_ms", millis(waited))
            .count("pictures", send.images.len() as u64)
            .flag("queued", send.queued.is_some())
            .flag("resumed", goes_on)
            .write();
        if send.queued.is_some()
            && let Some(ends) = block_in_place(|| self.refusal(send))
        {
            return Err(ends);
        }
        let asked = if run.is_command {
            Asked::Command(message)
        } else {
            Asked::Reply(message)
        };
        let mut work = self.work(&asked).await.map_err(|_| Ends::Broken)?;
        let over = work.run(ticket, &run.inbox, hear, &self.engines).await;
        let Ok(over) = over else {
            let (spent, written) = (work.uncounted, 0);
            block_in_place(|| self.count(&run.profile, &run.request, Cost { spent, written }));
            return Err(Ends::Broken);
        };
        Ok(Done { over, work, waited })
    }

    /// Saves a message that was stopped in the line, and says whether there was a reason to.
    /// Without the Python server the next start does it.
    async fn keep(&self, message: Message<'_>, replaced: bool) -> Result<bool, Ends> {
        let work = self.work(&Asked::Keep { message, replaced }).await;
        let answer = async { work?.answer(std::future::pending()).await };
        let answer = answer.await.map_err(|_| Ends::Broken)?;
        Ok(answer == true)
    }

    /// Why a message that waited may not be sent now: it was checked when it was queued, not since.
    fn refusal(&self, send: &Send) -> Option<Ends> {
        let refused = || -> anyhow::Result<Option<Ends>> {
            let user = self.access.session(&send.session)?;
            let is_own = user.is_some_and(|user| {
                user.profile == send.profile && (user.owner || !send.web_owner)
            });
            if !is_own {
                return Ok(Some(Ends::Refused(SAID.at("session_changed").words())));
            }
            let is_owner = self.access.is_owner(&send.profile)?;
            if is_closed(&self.maintenance) && !is_owner {
                return Ok(Some(Ends::Refused(MAINTENANCE)));
            }
            let words = self.usage.refusal(&send.profile, || Ok(is_owner))?;
            Ok(words.map(Ends::Limited))
        };
        refused().unwrap_or(Some(Ends::Broken))
    }

    /// Puts what a request did not get done first into its chat's queue: words the agent never took, and
    /// after an error the message itself. Returns whether nothing of it is wanted any more.
    fn leaves(&self, run: &Run, send: &Send, meta: &Meta, told: Told) -> bool {
        let (profile, chat) = (&*run.profile, &*run.chat);
        let is_deleted = || meta.existing && self.chats.of(profile).has(chat).is_ok_and(|is| !is);
        let is_gone = told.signed_out || !self.approved(profile) || is_deleted();
        let (mut took, unsaved) = run.inbox.all_and_unsaved();
        let left = match (is_gone, told.cut) {
            (true, _) => Vec::new(),
            (false, true) => unsaved,
            (false, false) => run.inbox.waiting(),
        };
        let words = |Steer { id, text }| Queued {
            id,
            speak: send.speak,
            opus: send.opus,
            effort: meta.effort.clone(),
            timezone: meta.timezone.clone(),
            web_owner: meta.web_owner,
            session: run.session.clone(),
            ..Queued::new(text).unwrap_or_default()
        };
        let mut back: Vec<Queued> = left.into_iter().rev().map(words).collect();
        let sent = self.queues.finished(profile, &run.request);
        took.extend(sent.iter().map(|item| item.id.clone()));
        let has_failed = run.ended().0 == Some("error");
        // It failed before its reply was saved.
        back.extend(sent.filter(|_| has_failed));
        let lost = self
            .queues
            .give_back(profile, chat, back, &took, has_failed);
        for _ in 0..lost {
            log_lost(profile);
        }
        is_gone
    }

    /// Starts what the chat's queue holds next, as the way its request ended allows.
    ///
    /// After `done`, or a stop that a person asked
    /// for, the chat's next message starts, else the one that waits longest elsewhere. After an error
    /// the message goes back first into its queue, which is held, and another chat's goes on. After a
    /// sign-out, a revoked account or a restart nothing starts.
    async fn go_on(self: &Arc<Self>, run: &Arc<Run>, told: Told, is_gone: bool) {
        let (profile, chat) = (&*run.profile, &*run.chat);
        let is_asked = told.asked && !told.cut && !is_gone;
        match run.ended().0 {
            Some("done") => self.start_next(profile, Some(chat)).await,
            Some("stopped") if is_asked => self.start_next(profile, Some(chat)).await,
            Some("error") => self.start_next(profile, None).await,
            _ => None,
        };
    }

    /// Starts the account's next message when nothing of it runs: the first of `prefer`, else the one
    /// that waits longest in a chat whose queue is not held.
    pub async fn start_next(
        self: &Arc<Self>,
        profile: &str,
        prefer: Option<&str>,
    ) -> Option<Arc<Run>> {
        if self.line.is_draining() || self.line.holds(profile) {
            return None;
        }
        let (chat, item) = block_in_place(|| {
            if !self.approved(profile) {
                return None;
            }
            let prefer = prefer.filter(|chat| self.queues.has(profile, chat));
            let chat = prefer.map(str::to_owned);
            let chat = chat.or_else(|| self.queues.oldest(profile))?;
            let item = self.queues.pop(profile, &chat, !self.access.is_local)?;
            Some((chat, item))
        })?;
        self.start_queued(profile, chat, item).await
    }

    /// Starts a message that waited. It is put back first when it cannot start.
    pub async fn start_queued(
        self: &Arc<Self>,
        profile: &str,
        chat: String,
        item: Queued,
    ) -> Option<Arc<Run>> {
        let started = match new_id() {
            Ok(request) => {
                let send = Send {
                    profile: profile.to_owned(),
                    session: item.session.clone(),
                    request,
                    chat: chat.clone(),
                    words: item.text.clone(),
                    images: item.images.clone(),
                    speak: item.speak,
                    opus: item.opus,
                    effort: item.effort.clone(),
                    timezone: item.timezone.clone(),
                    web_owner: item.web_owner,
                    queued: Some(item.clone()),
                    ..Send::default()
                };
                self.start(send).await.ok().map(|(run, _)| run)
            }
            Err(_) => None,
        };
        block_in_place(|| {
            if started.is_none() {
                self.put_back(profile, &chat, item);
            }
            self.queues.started(profile, &chat);
        });
        started
    }

    /// Puts a message that was taken first in its chat's queue again.
    pub fn put_back(&self, profile: &str, chat: &str, item: Queued) {
        let took = [item.id.clone()];
        let lost = self
            .queues
            .give_back(profile, chat, vec![item], &took, false);
        if lost > 0 {
            log_lost(profile);
        }
    }

    /// Stops the request that an account names. No restart goes on with it.
    pub fn stop(&self, profile: &str, request: &str, chat: &str, how: Manner) -> bool {
        let stopped = self.line.stop(profile, request, chat, how);
        if !stopped && !request.is_empty() {
            // Without the file a restart before it comes loses the stop.
            let _ = early::keep(&run::folder(&self.root, profile), request);
        }
        let run = lock(&self.runs).get(profile).cloned();
        if let Some(run) = run
            .filter(|run| stopped && run.is_going() && (run.request == request || run.chat == chat))
        {
            block_in_place(|| run.is_stopped(how));
        }
        stopped
    }

    /// Ends all of an account that was revoked, the calls of its computers too.
    pub fn stop_account(&self, account: &str) {
        self.line.stop_account(account);
        self.engines.rooms.end(account, None, false);
        self.titles.stop(account, None);
    }

    /// Ends the requests of an account: something that they use is gone.
    pub fn stop_profile(&self, profile: &str) {
        self.line.stop_profile(profile);
        self.engines.rooms.end(profile, None, true);
        self.titles.stop(profile, None);
    }

    /// Drops what a browser session queued and stops what it runs: it signed out.
    pub fn end_session(&self, profile: &str, session: &str) {
        // News that wait for a turn of this browser wait for the chat's next request instead.
        let gone = |key: &Key, (_, item): &mut (String, Queued)| {
            key.0 == profile && !session.is_empty() && item.session == session
        };
        let asked: Vec<_> = lock(&self.asked).extract_if(gone).collect();
        for (key, (chat, _)) in asked {
            let news = self.queues.take_news(profile, &chat);
            if !news.is_empty() {
                self.engines.rooms.waits(&key, news);
            }
        }
        self.queues.drop_session(profile, session);
        self.line.stop_session(profile, session);
        if !session.is_empty() {
            self.titles.stop(profile, Some(session));
        }
    }

    /// Whether this program lets nobody in any more: what it set aside goes on after the restart.
    pub fn is_stopping(&self) -> bool {
        self.line.is_draining()
    }

    /// Lets nobody in any more and sets aside what runs, for the next start to go on with. Returns
    /// how many that are, once their work has ended.
    pub async fn drain(&self) -> usize {
        let cut = self.line.drain();
        block_in_place(|| self.engines.rooms.end_all());
        for asked in &cut {
            let run = lock(&self.runs).get(&asked.profile).cloned();
            if let Some(run) = run.filter(|run| run.request == asked.request) {
                block_in_place(|| run.suspend());
            }
        }
        let mut under_way = self.under_way.subscribe();
        let all = under_way.wait_for(|count| *count == 0);
        let _ = timeout(LAST_WORDS, all).await;
        cut.len()
    }

    /// Takes the places of the requests that a restart or a crash cut, before anyone may send another,
    /// and tidies up after the ones that were over.
    pub async fn reserve(self: &Arc<Self>) -> Vec<Cut> {
        let accounts = block_in_place(|| {
            run::sweep(&self.root.join("queues"));
            self.cut()
        });
        let mut cut = Vec::new();
        for (profile, files) in accounts {
            let place = match files.first() {
                Some(file) => self.place_of(&profile, file).await.ok(),
                None => continue,
            };
            cut.push(Cut {
                profile,
                files,
                place,
            });
        }
        cut
    }

    /// Goes on with what a restart or a crash cut. No account waits for another one's.
    pub async fn resume(self: Arc<Self>, cut: Vec<Cut>) {
        let each = cut.into_iter().map(|account| {
            let life = Arc::clone(&self);
            tokio::spawn(async move { life.resume_account(account).await })
        });
        let mut resumed = 0;
        for account in each.collect::<Vec<_>>() {
            resumed += account.await.unwrap_or(0);
        }
        if resumed > 0 {
            let line = "Requests that a restart cut go on";
            Event::new(Level::Info, "web.runs.resumed", line)
                .count("runs", resumed)
                .write();
        }
    }

    /// The files of cut requests, by account.
    fn cut(&self) -> Vec<(String, Vec<PathBuf>)> {
        let entries = |folder: &Path| std::fs::read_dir(folder).into_iter().flatten().flatten();
        let mut found = Vec::new();
        for account in entries(&self.root.join("runs")) {
            let Ok(profile) = account.file_name().into_string() else {
                continue;
            };
            if !self.chats.profiles.join(&profile).is_dir() {
                continue;
            }
            run::sweep(&account.path());
            let files = entries(&account.path()).map(|file| file.path());
            let is_kept = |file: &PathBuf| file.extension().is_some_and(|kind| kind == "json");
            let mut files: Vec<_> = files.filter(is_kept).collect();
            files.sort();
            // A crash between its two files leaves a message in both.
            for file in &files {
                let Some(mut meta) = meta_of(file) else {
                    continue;
                };
                meta.took.truncate(meta.in_checkpoint);
                meta.took.extend(queued(&meta).map(|item| item.id));
                for id in &meta.took {
                    self.queues.remove(&profile, &meta.chat, id);
                }
            }
            found.push((profile, files));
        }
        found
    }

    async fn place_of(&self, profile: &str, file: &Path) -> Result<Ticket, NotYet> {
        let (chat, request) = run::names_of(file).ok_or(NotYet::Failed)?;
        let asked = line::Asked {
            profile: profile.to_owned(),
            request: request.to_owned(),
            session: String::new(),
            chat: chat.to_owned(),
        };
        let ticket = self.line.admit(asked, true).await;
        let ticket = ticket.map_err(NotYet::Refused)?;
        ticket.leaves(); // nobody waits behind it until its turn is asked for
        if let Some(how) = block_in_place(|| run::stopped(file)) {
            self.line.stop(profile, request, "", how);
        }
        Ok(ticket)
    }

    /// Goes on with an account's cut requests, one after the other, and returns how many that are. One
    /// that cannot go on now is tried again: its message must not wait for the next restart.
    async fn resume_account(self: &Arc<Self>, account: Cut) -> u64 {
        let (profile, mut place) = (account.profile, account.place);
        let mut resumed = 0;
        for file in account.files {
            let mut tries = 0;
            while tries < TRIES && !self.line.is_draining() {
                let went = match place.take() {
                    Some(place) => self.resume_one(place, &profile, &file).await,
                    None => match self.place_of(&profile, &file).await {
                        Ok(place) => self.resume_one(place, &profile, &file).await,
                        Err(not_yet) => Err(not_yet),
                    },
                };
                match went {
                    Ok(goes_on) => {
                        resumed += u64::from(goes_on);
                        break;
                    }
                    Err(NotYet::Refused(Refused::Stopped)) => {
                        block_in_place(|| run::forget(&file)); // someone stopped it meanwhile
                        break;
                    }
                    Err(NotYet::Refused(_)) => {}
                    Err(NotYet::Failed) => tries += 1,
                }
                sleep(AGAIN).await;
            }
        }
        resumed
    }

    async fn resume_one(
        self: &Arc<Self>,
        ticket: Ticket,
        profile: &str,
        file: &Path,
    ) -> Result<bool, NotYet> {
        let lease = match block_in_place(|| lease(&run::folder(&self.root, profile))) {
            // Another program has the account, as one that takes its time to stop.
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                return Err(NotYet::Refused(Refused::Busy));
            }
            taken => taken?,
        };
        let before = block_in_place(|| meta_of(file));
        let queued = before.as_ref().and_then(queued);
        let asked = Asked::Recover { profile, file };
        let work = self.work(&asked).await?;
        // Whoever stops it meanwhile stops it in the line: what it did before the cut is kept.
        let left = work.answer(std::future::pending()).await;
        if left.is_err() && ticket.told().asked {
            block_in_place(|| run::forget(file));
            return Ok(false);
        }
        let left = left?;
        if !left.is_object() {
            block_in_place(|| {
                // The saved reply has all that the agent took.
                for meta in before.iter().filter(|_| left.is_string()) {
                    for id in &meta.took {
                        self.queues.remove(profile, &meta.chat, id);
                    }
                }
                run::forget(file);
            });
            drop((lease, ticket));
            if let Some(chat) = left.as_str() {
                self.start_next(profile, Some(chat)).await; // its reply was saved before the cut
            }
            return Ok(false);
        }
        let mut meta: Meta = serde_json::from_str(&left.to_string())?;
        // The file may take that right away, and never give it.
        meta.web_owner &= block_in_place(|| self.access.is_owner(profile))?;
        meta.queued = queued.as_ref().map(|item| json!(item));
        let profile = profile.to_owned();
        let owner = Owner {
            profile: profile.clone(),
            session: String::new(),
            is_command: false,
        };
        let run = block_in_place(|| Run::restore(owner, &meta, file.to_owned()))?;
        let is_saved = block_in_place(|| {
            let is_saved = run.save(&meta);
            if let Some(item) = queued {
                self.queues.began(&profile, &meta.request, item, true);
            }
            is_saved
        });
        let send = Send {
            profile,
            request: meta.request.clone(),
            chat: meta.chat.clone(),
            words: meta.display.clone(),
            images: meta.images.clone(),
            ..Send::default()
        };
        ticket.want();
        let life = Arc::clone(self);
        self.launch(Drive {
            ticket,
            lease,
            send,
            is_saved,
            hear: Hear { life, run, meta },
            goes_on: true,
        });
        Ok(true)
    }

    /// Counts what a piece of work used, finished or not.
    fn count(&self, profile: &str, request: &str, Cost { spent, written }: Cost) {
        let counted = || {
            if spent != Spent::default() {
                self.usage.record(profile, spent, "", "web")?;
            }
            self.usage.wrote(profile, written)
        };
        if counted().is_err() {
            Event::new(
                Level::Error,
                "web.uncounted",
                "What a message used was not counted",
            )
            .request(request)
            .code("account", profile)
            .write();
        }
    }

    /// Sums a chat up for the page's button. The answer is what the page gets: a status and a body.
    pub async fn compact(
        &self,
        profile: &str,
        session: &str,
        chat: &str,
        focus: &str,
    ) -> anyhow::Result<Result<(u16, Value), Refused>> {
        let request = new_id()?;
        let asked = line::Asked {
            profile: profile.to_owned(),
            request: request.clone(),
            session: session.to_owned(),
            chat: chat.to_owned(),
        };
        let ticket = match self.line.admit(asked, false).await {
            Ok(ticket) => ticket,
            Err(refused) => return Ok(Err(refused)),
        };
        let folder = run::folder(&self.root, profile);
        let _lease = match block_in_place(|| lease(&folder)) {
            Ok(lease) => lease,
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                return Ok(Err(Refused::Busy));
            }
            Err(error) => return Err(error.into()),
        };
        let revoked = async {
            self.revoked(profile).await;
            ticket.stop.set();
            std::future::pending::<()>().await;
        };
        let sums_up = async {
            if let Err(refused) = ticket.seat(|_| ()).await {
                return Ok(Err(refused));
            }
            let asked = Asked::Compact {
                profile,
                request: &request,
                chat,
                focus,
            };
            let mut work = self.work(&asked).await?;
            let said = match work.sums_up(&ticket, &self.engines).await {
                Ok(said) => said,
                Err(error) => {
                    // What the engine used counts, whatever became of the worker.
                    let (spent, written) = (work.uncounted, 0);
                    block_in_place(|| self.count(profile, &request, Cost { spent, written }));
                    return Err(error.into());
                }
            };
            let cost = Cost::deserialize(&said)?;
            block_in_place(|| self.count(profile, &request, cost));
            let status = said["status"]
                .as_u64()
                .and_then(|status| status.try_into().ok());
            Ok(Ok((status.unwrap_or(500), said["body"].clone())))
        };
        tokio::select! {
            said = sums_up => said,
            () = revoked => Ok(Err(Refused::Stopped)),
        }
    }
}

/// Keeps every other server away from an account's runs until it is dropped.
#[derive(Debug)]
struct Lease(File);

impl Drop for Lease {
    /// Closing the file is not enough: a program that is just being started may have it open as well.
    fn drop(&mut self) {
        let _ = flock(&self.0, FlockOperation::Unlock);
    }
}

fn lease(folder: &Path) -> io::Result<Lease> {
    super::files::make(folder)?;
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC;
    let folder: File = rustix::fs::open(folder, flags, Mode::empty())?.into();
    flock(&folder, FlockOperation::NonBlockingLockExclusive)?;
    Ok(Lease(folder))
}

/// The entry of the queue that a cut request was.
fn queued(meta: &Meta) -> Option<Queued> {
    Queued::read(meta.queued.as_ref()?)
}

/// What a cut request was kept with.
fn meta_of(file: &Path) -> Option<Meta> {
    serde_json::from_slice(&std::fs::read(file).ok()?).ok()
}

fn log_lost(profile: &str) {
    let line = "A message that waited is lost: its queue is full";
    Event::new(Level::Warning, "web.queue.unsaved", line)
        .code("account", profile)
        .write();
}

fn millis(time: Duration) -> u64 {
    u64::try_from(time.as_millis()).unwrap_or(u64::MAX)
}

fn log_end(
    run: &Run,
    is_cut: bool,
    failed: &str,
    (began, waited): (Instant, Option<Duration>),
    timings: Option<&Map<String, Value>>,
) {
    let (ended, events) = run.ended();
    let outcome = match ended {
        _ if is_cut => Outcome::Cut,
        Some("done") if failed.is_empty() => Outcome::Ok,
        Some("done" | "error") => Outcome::Failed,
        _ => Outcome::Stopped,
    };
    let level = if matches!(outcome, Outcome::Failed) {
        Level::Warning
    } else {
        Level::Info
    };
    let mut line = Event::new(level, "web.run.ended", "The answer to a message ended")
        .request(&run.request)
        .code("account", &run.profile)
        .outcome(outcome)
        .took(began.elapsed())
        .count("events", events);
    if !failed.is_empty() {
        line = line.error(failed);
    }
    if let (Some(waited), Some(timings)) = (waited, timings) {
        line = line.count("waited_ms", millis(waited));
        let wait = timings.get("model_wait_s").and_then(Value::as_f64);
        let wait = Duration::try_from_secs_f64(wait.unwrap_or(0.0)).unwrap_or_default();
        line = line.count("model_wait_ms", millis(wait));
    }
    line.write();
}

#[cfg(test)]
mod tests;
