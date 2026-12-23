//! One connection: what an app asks, and the sessions it has open.

use std::{
    collections::{BTreeSet, VecDeque},
    io::{self, Read, Write},
    panic::{AssertUnwindSafe, catch_unwind},
    path::PathBuf,
    sync::{Arc, Condvar, Mutex, atomic::Ordering},
    time::Duration,
};

use jarvis_contracts::{EFFORTS, is_effort};
use jarvis_program::{
    log::{Event, Level},
    pyjson::is_printable,
    raw::Raw,
};
use serde_json::{Value, json};

use crate::{
    Agent, Agents, Announcement, EDITOR, Mode, News, Pushes, Unmade,
    blocks::shown,
    latch::{Crew, Latch, lock},
    said::{ERRORS, LIMITS, SAID, WAITS, say},
    session::{Note, Run, Session, State},
    store::{self, Store},
    wire::{Id, Line, Lines, Out},
};

const CODES: jarvis_contracts::Json = jarvis_contracts::ERRORS.at("editor");
const NOT_JSON: i32 = CODES.at("parse").code();
const NO_REQUEST: i32 = CODES.at("invalid_request").code();
const NO_METHOD: i32 = CODES.at("unknown_method").code();
const WRONG: i32 = CODES.at("invalid_params").code();
const FAILED: i32 = CODES.at("internal").code();
const BUSY: i32 = CODES.at("busy").code();
/// The one version of the protocol there is here. An app that wants another decides whether it goes on.
const VERSION: u32 = 1;
const LONGEST_FOLDER: usize = LIMITS.at("folder_characters").whole();
const MOST_PUSHES: usize = LIMITS.at("pushes").whole();

const fn seconds(name: &str) -> Duration {
    Duration::from_secs(WAITS.at(name).whole() as u64)
}

/// How much and how long.
#[derive(Clone, Debug)]
pub struct Limits {
    /// Characters of one message.
    pub line: usize,
    pub sessions: usize,
    /// Sessions kept on the disk.
    pub kept: usize,
    /// How long a prompt waits for the end of a request that was stopped.
    pub stopped: Duration,
    /// How long all work has to end once the connection is closed.
    pub close: Duration,
    /// Between two looks for a running Jarvis.
    pub feed: Duration,
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            line: LIMITS.at("line_characters").whole(),
            sessions: EDITOR.at("sessions").whole(),
            kept: LIMITS.at("kept_sessions").whole(),
            stopped: seconds("stopped_s"),
            close: seconds("close_s"),
            feed: seconds("feed_s"),
        }
    }
}

/// What one connection is given.
pub struct Setup {
    pub agents: Arc<dyn Agents>,
    pub version: String,
    /// The modes a session may be in, the first one at its start. None is offered when it is empty.
    pub modes: Vec<Mode>,
    /// Where sessions are kept for `session/load`.
    pub kept: Option<PathBuf>,
    pub news: Option<Arc<dyn News>>,
    pub pushes: Option<Arc<dyn Pushes>>,
    pub limits: Limits,
}

/// Why a request gets an error, and its number.
pub(crate) struct Wrong(pub i32, pub String);

impl Wrong {
    pub fn said(code: i32, words: &str) -> Self {
        Self(code, ERRORS.at(words).words().into())
    }

    pub fn busy() -> Self {
        Self::said(BUSY, "busy")
    }

    pub fn no_session() -> Self {
        Self::said(WRONG, "session")
    }

    pub fn no_prompt() -> Self {
        Self::said(WRONG, "prompt")
    }

    pub fn failed(words: &str) -> Self {
        Self::said(FAILED, words)
    }

    pub fn broken(kind: &str) -> Self {
        Self(FAILED, say(ERRORS.at("broken"), &[("kind", kind)]))
    }
}

pub(crate) type Answer = Result<Value, Wrong>;
type Closer = Box<dyn Fn() + Send + Sync>;

pub(crate) struct Server {
    pub agents: Arc<dyn Agents>,
    version: String,
    modes: Vec<Mode>,
    pub store: Option<Store>,
    pub pushes: Option<Arc<dyn Pushes>>,
    pub limits: Limits,
    pub out: Mutex<Out>,
    /// In the order they were opened. Only the thread that reads opens and closes them.
    sessions: Mutex<Vec<Arc<Session>>>,
    pub closing: Latch,
    pub crew: Arc<Crew>,
    /// Ends the announcements that are followed now.
    news: Mutex<Option<Closer>>,
    queue: Queue,
}

type Push = (Arc<Announcement>, BTreeSet<String>);

/// Announcements that wait to be sent into the app's threads.
#[derive(Default)]
struct Queue {
    waiting: Mutex<(VecDeque<Push>, bool)>,
    more: Condvar,
}

/// An app on the other side.
pub struct Connection(pub(crate) Arc<Server>);

impl Connection {
    pub fn new(out: impl Write + Send + 'static, setup: Setup) -> Self {
        let kept = setup.limits.kept;
        let server = Arc::new(Server {
            agents: setup.agents,
            version: setup.version,
            modes: setup.modes,
            store: setup.kept.map(|folder| Store { folder, most: kept }),
            pushes: setup.pushes,
            limits: setup.limits,
            out: Mutex::new(Out::new(out)),
            sessions: Mutex::default(),
            closing: Latch::default(),
            crew: Arc::default(),
            news: Mutex::default(),
            queue: Queue::default(),
        });
        if let Some(news) = setup.news {
            let listening = Arc::clone(&server);
            let work = move || listening.listen(&*news);
            server.crew.start("acp-announcements", work);
        }
        Self(server)
    }

    /// Answers the app until its input ends, and then stops what is under way.
    pub fn serve(&self, source: impl Read) -> io::Result<()> {
        let read = self.0.read(source);
        self.close();
        read
    }

    /// Stops all work, and waits for its end as long as may be.
    pub fn close(&self) {
        self.0.close();
    }

    /// The announcements that wait in an open session, for tests.
    #[doc(hidden)]
    pub fn waiting(&self, session: &str) -> Option<Vec<String>> {
        let words = |note: &Note| match note {
            Note::Heard(item) => item.words.clone(),
            Note::Sent(item) => item.words.clone(),
        };
        let session = self.0.found(session)?;
        let state = session.state();
        Some(state.notes.iter().map(words).collect())
    }
}

impl Server {
    fn read(self: &Arc<Self>, source: impl Read) -> io::Result<()> {
        let mut lines = Lines::new(source, self.limits.line);
        while let Some(line) = lines.next()? {
            match line {
                Line::TooLong => self.error(&Id::none(), &Wrong::said(NO_REQUEST, "line")),
                Line::Words(line) if jarvis_settings::words::strip(&line).is_empty() => {}
                Line::Words(line) => self.message(&line),
            }
        }
        Ok(())
    }

    fn close(&self) {
        self.closing.set();
        // One that hangs in T3 Code's program is left: nobody waits for it.
        drop(lock(&self.queue.waiting));
        self.queue.more.notify_all();
        if let Some(close) = &*lock(&self.news) {
            close();
        }
        for session in self.sessions() {
            self.stop(&session, false);
        }
        self.crew.wait(self.limits.close);
    }

    pub fn sessions(&self) -> Vec<Arc<Session>> {
        lock(&self.sessions).clone()
    }

    fn found(&self, id: &str) -> Option<Arc<Session>> {
        let sessions = lock(&self.sessions);
        sessions.iter().find(|session| session.id == id).cloned()
    }

    // What is written. The app has gone when it cannot be, and nothing more of a session is.

    fn send(&self, write: impl FnOnce(&mut Out) -> io::Result<()>) -> bool {
        let is_sent = write(&mut lock(&self.out)).is_ok();
        if !is_sent {
            self.closing.set();
        }
        is_sent
    }

    pub fn result(&self, id: &Id, result: &Value) {
        self.send(|out| out.result(id, result));
    }

    pub fn error(&self, id: &Id, wrong: &Wrong) {
        self.send(|out| out.error(id, wrong.0, &wrong.1));
    }

    /// Writes an update of a session, unless it is closed or its request was stopped. That is looked at
    /// under the lock, so nothing follows the answer to a stop.
    pub fn update(&self, session: &Session, run: Option<&Run>, update: &Value) -> bool {
        let mut out = lock(&self.out);
        let is_stopped = run.is_some_and(|run| run.cancel.is_set());
        if session.is_closed() || is_stopped || self.closing.is_set() {
            return false;
        }
        let is_sent = out.update(&session.id, update).is_ok();
        if !is_sent {
            self.closing.set();
        }
        is_sent
    }

    pub fn stop(&self, session: &Session, close: bool) {
        let mut state = session.state();
        let _alone = lock(&self.out);
        if close {
            session.is_closed.store(true, Ordering::Release);
        }
        state.stops += 1;
        if let Some(run) = session.run() {
            run.cancel.set();
        }
    }

    // What is asked.

    fn message(self: &Arc<Self>, line: &str) {
        let wrong = |code, words| self.error(&Id::none(), &Wrong::said(code, words));
        let Some(message) = Raw::line(line) else {
            return wrong(NOT_JSON, "json");
        };
        if !message.is_object() {
            return wrong(NO_REQUEST, "message");
        }
        let [id, method, params] = message.get(["id", "method", "params"]);
        let Some(method) = method.and_then(Raw::words) else {
            return; // the answer to a question that nobody here asked
        };
        let params = Params(params.filter(|params| params.is_object()));
        let Some(id) = id else {
            if method == "session/cancel"
                && let Some(session) = self.found(&params.shown("sessionId"))
            {
                self.stop(&session, false);
            }
            return; // a notification gets no answer
        };
        let is_number = id.is_whole() && !matches!(id.written(), "true" | "false");
        if !is_number && id.words().is_none() {
            return wrong(NO_REQUEST, "id");
        }
        let id = Id(id.written().into());
        self.attempt(&id, || self.answer(&id, &method, params));
    }

    /// Does what a request asks, and answers it with why that failed.
    pub fn attempt(&self, id: &Id, does: impl FnOnce() -> Result<(), Wrong>) {
        let done = catch_unwind(AssertUnwindSafe(does));
        if let Err(wrong) = done.unwrap_or_else(|_| Err(Wrong::failed("failed"))) {
            self.error(id, &wrong);
        }
    }

    fn answer(self: &Arc<Self>, id: &Id, method: &str, params: Params<'_>) -> Result<(), Wrong> {
        match method {
            "initialize" => self.result(id, &self.begin(params)?),
            "session/new" => {
                let (session, answer) = self.open(params)?;
                self.result(id, &answer);
                self.offer_commands(&session);
            }
            "session/load" if self.store.is_some() => {
                let (session, answer) = self.load(params)?;
                self.result(id, &answer);
                self.offer_commands(&session);
            }
            "session/prompt" => self.prompt(id, params)?,
            "session/close" => {
                let session = self.session(params)?;
                self.stop(&session, true);
                self.remove(&session);
                self.result(id, &json!({}));
            }
            "session/set_config_option" => {
                let answer = self.set_option(params)?;
                self.result(id, &answer);
            }
            _ => {
                let words = say(ERRORS.at("method"), &[("method", method)]);
                return Err(Wrong(NO_METHOD, words));
            }
        }
        Ok(())
    }

    fn begin(&self, params: Params<'_>) -> Answer {
        let version = params
            .get("protocolVersion")
            .filter(|version| version.is_whole() && !matches!(version.written(), "true" | "false"));
        if version.is_none() {
            return Err(Wrong::said(WRONG, "version"));
        }
        Ok(json!({
            "protocolVersion": VERSION,
            "agentCapabilities": {
                "loadSession": self.store.is_some(),
                "sessionCapabilities": {"close": {}},
                "promptCapabilities": {"image": true, "audio": false, "embeddedContext": false},
                "mcpCapabilities": {"http": false, "sse": false},
            },
            "agentInfo": {"name": "jarvis", "title": "Jarvis", "version": self.version},
            "authMethods": [],
        }))
    }

    pub fn session(&self, params: Params<'_>) -> Result<Arc<Session>, Wrong> {
        self.found(&params.shown("sessionId"))
            .ok_or_else(Wrong::no_session)
    }

    // Sessions

    fn open(self: &Arc<Self>, params: Params<'_>) -> Result<(Arc<Session>, Value), Wrong> {
        let is_full = self.is_full()?;
        let id = store::session().map_err(|_| Wrong::failed("failed"))?;
        let synced = store::now();
        let folder = folder(params);
        let mode = self.modes.first();
        let agent = self.agent(&id, mode.map_or("", |mode| &mode.id), &folder)?;
        let effort = mode.map_or("", |mode| &mode.effort);
        let session = self.add((id, folder), mode, effort, agent, synced, is_full)?;
        let mut answer = json!({"sessionId": session.id});
        if let (Some(answer), Value::Object(offered)) =
            (answer.as_object_mut(), self.offered(&session.state()))
        {
            answer.extend(offered);
        }
        Ok((session, answer))
    }

    /// Opens a session of an earlier run again: its mode, its effort and what it remembers. An ID with
    /// nothing kept opens an empty one, as T3 Code gives up a thread that cannot be opened.
    fn load(self: &Arc<Self>, params: Params<'_>) -> Result<(Arc<Session>, Value), Wrong> {
        let id = params.get("sessionId").and_then(Raw::words);
        let id = id
            .filter(|id| store::is_session(id))
            .ok_or_else(Wrong::no_session)?;
        if let Some(open) = self.found(&id) {
            let offered = self.offered(&open.state());
            return Ok((open, offered));
        }
        let is_full = self.is_full()?;
        let folder = folder(params);
        // Whoever forgets the sessions does so before all of this or after it.
        let alone = self.store.as_ref().map(Store::lock);
        if let Some(Err(error)) = &alone {
            not_kept(error);
        }
        let synced = store::now(); // before anything is read, so a forgetting after it is seen
        let settings = self.store.as_ref().map(|store| store.settings(&id));
        let settings = settings.unwrap_or_default();
        let mode = self
            .modes
            .iter()
            .find(|mode| settings.get("model").is_some_and(|kept| *kept == mode.id));
        let mode = mode.or_else(|| self.modes.first());
        let agent = self.agent(&id, mode.map_or("", |mode| &mode.id), &folder)?;
        drop(alone);
        let effort = settings.get("effort").and_then(Value::as_str);
        let effort = effort.filter(|effort| is_effort(effort));
        let effort = effort.unwrap_or_else(|| mode.map_or("", |mode| &mode.effort));
        let session = self.add(
            (id, folder),
            mode,
            effort,
            Arc::clone(&agent),
            synced,
            is_full,
        )?;
        for (request, reply) in agent.history() {
            self.say(&session, None, "user_message_chunk", &request);
            self.say(&session, None, "agent_message_chunk", &reply);
        }
        let offered = self.offered(&session.state());
        Ok((session, offered))
    }

    /// Whether another session has to make room for one more. An error when none can.
    fn is_full(&self) -> Result<bool, Wrong> {
        let sessions = self.sessions();
        let is_full = sessions.len() >= self.limits.sessions;
        if is_full && sessions.iter().all(|session| session.run().is_some()) {
            return Err(self.all_busy());
        }
        Ok(is_full)
    }

    fn all_busy(&self) -> Wrong {
        let most = self.limits.sessions.to_string();
        Wrong(FAILED, say(ERRORS.at("sessions"), &[("most", &most)]))
    }

    fn add(
        &self,
        (id, folder): (String, String),
        mode: Option<&Mode>,
        effort: &str,
        agent: Arc<dyn Agent>,
        synced: f64,
        is_full: bool,
    ) -> Result<Arc<Session>, Wrong> {
        if !effort.is_empty() {
            agent.set_effort(effort);
        }
        if is_full {
            self.make_room()?;
        }
        let mode = mode.map_or_else(String::new, |mode| mode.id.clone());
        let state = State {
            effort: effort.into(),
            agents: vec![(mode.clone(), agent)],
            mode,
            notes: Vec::new(),
            stops: 0,
            synced,
            clearing: None,
            waiting: 0,
        };
        let session = Arc::new(Session::new(id, folder, state));
        lock(&self.sessions).push(Arc::clone(&session));
        Ok(session)
    }

    /// Closes the oldest session that answers nothing.
    fn make_room(&self) -> Result<(), Wrong> {
        for session in self.sessions() {
            let _state = session.state();
            if session.run().is_none() {
                let _alone = lock(&self.out);
                session.is_closed.store(true, Ordering::Release);
                self.remove(&session);
                return Ok(());
            }
        }
        Err(self.all_busy())
    }

    fn remove(&self, session: &Arc<Session>) {
        lock(&self.sessions).retain(|open| !Arc::ptr_eq(open, session));
    }

    /// The agent of a session for a mode, with the conversation that was kept.
    fn agent(
        self: &Arc<Self>,
        id: &str,
        mode: &str,
        folder: &str,
    ) -> Result<Arc<dyn Agent>, Wrong> {
        let agent = self.agents.open(id, mode).map_err(|why| match why {
            Unmade::Because(why) => Wrong(FAILED, why),
            Unmade::Failed => Wrong::failed("failed"),
        })?;
        if let Some(store) = &self.store {
            agent.load(&store.conversation(id, mode));
        }
        if !folder.is_empty() {
            agent.set_folder(folder);
        }
        let (server, id) = (Arc::downgrade(self), id.to_owned());
        agent.follow(Arc::new(move |tasks| {
            let session = server.upgrade().and_then(|server| {
                let session = server.found(&id)?;
                Some((server, session))
            });
            let Some((server, session)) = session else {
                return; // it is not open yet, or no more
            };
            let entry = |task: &crate::Task| json!({"content": task.content, "priority": "medium", "status": task.status});
            let entries: Vec<_> = tasks.iter().map(entry).collect();
            let run = session.run();
            server.update(&session, run.as_deref(), &json!({"sessionUpdate": "plan", "entries": entries}));
        }));
        Ok(agent)
    }

    fn offer_commands(&self, session: &Session) {
        let clear = json!({"name": "clear", "description": SAID.at("clear").words()});
        let update =
            json!({"sessionUpdate": "available_commands_update", "availableCommands": [clear]});
        self.send(|out| out.update(&session.id, &update));
    }

    /// A session's mode and effort with all there are, or an empty answer where there are none.
    fn offered(&self, state: &State) -> Value {
        if self.modes.is_empty() {
            return json!({});
        }
        let efforts = |name: &str| {
            let each = EFFORTS
                .iter()
                .map(|(value, shown)| json!({"value": value, name: shown}));
            each.collect::<Vec<_>>()
        };
        let modes = self
            .modes
            .iter()
            .map(|mode| json!({"value": mode.id, "name": mode.name, "description": mode.about}));
        let models = self.modes.iter().map(|mode| {
            json!({
                "modelId": mode.id,
                "name": mode.name,
                "description": mode.about,
                "_meta": {"reasoningEfforts": efforts("label"), "reasoningEffort": mode.effort},
            })
        });
        json!({
            "configOptions": [
                {
                    "id": "model",
                    "name": "Model",
                    "category": "model",
                    "type": "select",
                    "currentValue": state.mode,
                    "options": modes.collect::<Vec<_>>(),
                },
                {
                    "id": "effort",
                    "name": "Effort",
                    "description": SAID.at("thinks").words(),
                    "category": "thought_level",
                    "type": "select",
                    "currentValue": state.effort,
                    "options": efforts("name"),
                },
            ],
            "models": {
                "currentModelId": state.mode,
                "availableModels": models.collect::<Vec<_>>(),
            },
        })
    }

    /// Changes a session's mode or effort. Each mode has an agent of its own, which stays, so that
    /// going back to a mode goes on with its conversation.
    fn set_option(self: &Arc<Self>, params: Params<'_>) -> Answer {
        let session = self.session(params)?;
        let option = params.get("configId").and_then(Raw::words);
        let value = params.get("value").and_then(Raw::words).unwrap_or_default();
        let mode = self.modes.iter().find(|mode| mode.id == value);
        match (option.as_deref(), mode) {
            (Some("model"), Some(mode)) => {
                let there = idle(&session)?.agent_of(&mode.id);
                let agent = match there {
                    Some(agent) => agent,
                    None => self.agent(&session.id, &mode.id, &session.folder)?, // may take a while
                };
                let mut state = idle(&session)?;
                if state.agent_of(&mode.id).is_none() {
                    state.agents.push((mode.id.clone(), Arc::clone(&agent)));
                }
                state.mode.clone_from(&mode.id);
                state.effort.clone_from(&mode.effort);
                agent.set_effort(&mode.effort);
                Ok(self.offered(&state))
            }
            (Some("effort"), _) if !self.modes.is_empty() && is_effort(&value) => {
                let mut state = idle(&session)?;
                if let Some(agent) = state.agent() {
                    agent.set_effort(&value);
                }
                state.effort = value;
                Ok(self.offered(&state))
            }
            _ => {
                let (option, value) = (params.shown("configId"), params.shown("value"));
                let with = [("option", option.as_str()), ("value", value.as_str())];
                Err(Wrong(WRONG, say(ERRORS.at("option"), &with)))
            }
        }
    }

    // Announcements

    /// Passes on what the running Jarvis announces, and looks for it again when it goes.
    fn listen(self: &Arc<Self>, news: &dyn News) {
        while !self.closing.is_set() {
            if let Ok(Some(mut feed)) = news.follow() {
                *lock(&self.news) = Some(feed.closer());
                if !self.closing.is_set() {
                    while let Some(item) = feed.next() {
                        self.announce(Arc::new(item));
                    }
                }
                if let Some(close) = lock(&self.news).take() {
                    close();
                }
            }
            self.closing.wait(self.limits.feed);
        }
    }

    /// Keeps an announcement for the next reply of each session, as T3 Code drops what comes without a
    /// prompt, and has it sent into the app's threads.
    pub fn announce(self: &Arc<Self>, item: Arc<Announcement>) {
        let sessions = self.sessions();
        for session in &sessions {
            session.state().keep(Note::Heard(Arc::clone(&item)));
        }
        let folders = sessions.iter().map(|session| session.folder.clone());
        let projects: BTreeSet<_> = folders.filter(|folder| !folder.is_empty()).collect();
        let Some(pushes) = self.pushes.clone().filter(|_| !projects.is_empty()) else {
            return;
        };
        let mut waiting = lock(&self.queue.waiting);
        if waiting.0.len() == MOST_PUSHES {
            waiting.0.pop_front();
        }
        waiting.0.push_back((item, projects));
        if !waiting.1 {
            let server = Arc::clone(self);
            let thread = std::thread::Builder::new().name("acp-push".into());
            waiting.1 = thread.spawn(move || server.push_each(&*pushes)).is_ok();
        }
        drop(waiting);
        self.queue.more.notify_all();
    }

    fn push_each(&self, pushes: &dyn Pushes) {
        loop {
            let waiting = lock(&self.queue.waiting);
            let is_quiet = |waiting: &mut (VecDeque<Push>, bool)| {
                waiting.0.is_empty() && !self.closing.is_set()
            };
            let waited = self.queue.more.wait_while(waiting, is_quiet);
            let mut waiting = waited.unwrap_or_else(std::sync::PoisonError::into_inner);
            if self.closing.is_set() {
                return;
            }
            let next = waiting.0.pop_front();
            drop(waiting);
            if let Some((item, projects)) = next {
                self.push(pushes, &item, &projects);
            }
        }
    }

    /// Sends one. A session of a project it was sent for need not keep it, unless it came back as a
    /// prompt meanwhile and could not be shown.
    fn push(&self, pushes: &dyn Pushes, item: &Arc<Announcement>, projects: &BTreeSet<String>) {
        let sent = catch_unwind(AssertUnwindSafe(|| pushes.push(item, projects)));
        let sent = match sent {
            Ok(Ok(sent)) => sent,
            failed => {
                let event = Event::new(
                    Level::Warning,
                    "acp.announcement.kept",
                    "An announcement could not be sent into T3 Code; the next reply has it",
                );
                match failed {
                    Ok(Err(error)) => event.error(error.kind()).write(),
                    _ => event.write(),
                }
                return;
            }
        };
        let is_it = |note: &Note| matches!(note, Note::Heard(kept) if Arc::ptr_eq(kept, item));
        for session in self.sessions() {
            if sent.contains(&session.folder) {
                session.state().notes.retain(|note| !is_it(note));
            }
        }
    }
}

/// A session's state while it answers nothing, so that it may be changed.
pub(crate) fn idle(session: &Session) -> Result<std::sync::MutexGuard<'_, State>, Wrong> {
    let state = session.state();
    if session.is_closed() {
        return Err(Wrong::no_session());
    }
    if session.run().is_some() {
        return Err(Wrong::busy());
    }
    Ok(state)
}

pub(crate) fn not_kept(error: &io::Error) {
    let words = "A session of a coding app could not be kept or read";
    Event::new(Level::Warning, "acp.session.not_kept", words)
        .error(error.kind())
        .write();
}

/// The parameters of a request.
#[derive(Clone, Copy)]
pub(crate) struct Params<'a>(Option<Raw<'a>>);

impl<'a> Params<'a> {
    pub fn get(self, name: &str) -> Option<Raw<'a>> {
        let [value] = self.0?.get([name]);
        value
    }

    /// One as Python puts it into a sentence.
    fn shown(self, name: &str) -> String {
        self.get(name).map_or_else(|| "None".into(), shown)
    }
}

/// The whole path of the project folder a session is opened in, else "". The model is told of it, so one
/// that holds a line break or never ends counts as none.
fn folder(params: Params<'_>) -> String {
    let folder = params.get("cwd").and_then(Raw::words).unwrap_or_default();
    let is_one = folder.starts_with('/')
        && folder.chars().count() <= LONGEST_FOLDER
        && folder.chars().all(is_printable);
    if is_one { folder } else { String::new() }
}
