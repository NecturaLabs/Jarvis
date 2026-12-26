//! Commands that go on beside a chat. The engine that began them stays, with its sandbox and the ways out of
//! its commands, until the last one is over. The chat's next request goes to that engine.
//!
//! What runs is also written to the profile's folder. What stands there when this server starts was cut.

use std::{
    collections::{BTreeMap, HashMap},
    fs,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, MutexGuard, OnceLock, PoisonError},
    time::Duration,
};

use jarvis_contracts::{Json, TEXTS};
use jarvis_program::log::{Event as Log, Level};
use serde::{Deserialize, Serialize};
use serde_json::json;
use tokio::sync::{mpsc, oneshot, watch};

use super::{
    childlog::ChildLog,
    lines,
    meter::Clock,
    network::Network,
    sandbox::{Engine, Prepared},
};

const CUT: Json = TEXTS.at("command").at("cut");
/// Chats of one account with commands that go on.
const MOST: usize = 3;
const FILE: &str = "tasks.json";
/// How long an engine may take to say that it stands still, so that the next request can have it.
const LEAVES: Duration = Duration::from_secs(5);
/// How often it is asked whether an account whose commands go on may still use the service.
const ASKS: Duration = Duration::from_secs(1);

/// A command that runs beside its chat.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
pub struct Task {
    pub id: String,
    pub command: String,
    /// The newest line that it printed.
    #[serde(default)]
    pub line: String,
    #[serde(default)]
    pub seconds: u64,
}

/// Which chat it is: its profile and its transcript.
pub type Key = (String, String);

/// Whoever begins a turn for what a command has to tell.
pub trait Hears: Send + Sync {
    fn news(&self, of: &Key, news: Vec<String>);
    /// Why nothing of the account may run any more, if so.
    fn ends(&self, profile: &str) -> Option<Why>;
}

/// Why the commands of an account end.
#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Why {
    /// It is no longer let in, so nobody is left to tell.
    Revoked,
    /// The service is under maintenance. The chat's next request hears of it.
    Closed,
}

/// What the running commands of a chat need. A request has it while it runs.
pub struct Stays {
    pub engine: Engine,
    pub network: Arc<Network>,
    pub prepared: Prepared,
    pub clock: Clock,
    pub log: ChildLog,
    pub room: Arc<Room>,
    pub orders: mpsc::UnboundedReceiver<Order>,
}

pub enum Order {
    /// End one command.
    Stop(String),
    /// The chat's next request takes over.
    Leave(oneshot::Sender<Stays>),
    /// End all of them.
    End,
}

/// The commands of one chat, for whoever shows or stops them.
pub struct Room {
    tasks: watch::Sender<Vec<Task>>,
    orders: mpsc::UnboundedSender<Order>,
}

impl Room {
    pub fn new() -> (Arc<Self>, mpsc::UnboundedReceiver<Order>) {
        let (orders, taken) = mpsc::unbounded_channel();
        let tasks = watch::Sender::default();
        (Arc::new(Self { tasks, orders }), taken)
    }

    pub fn tasks(&self) -> Vec<Task> {
        self.tasks.borrow().clone()
    }

    pub fn shows(&self, tasks: Vec<Task>) {
        self.tasks.send_replace(tasks);
    }
}

/// The commands of a chat while a request has their engine. They end with it when the request does not get to
/// its end, and are not listed any more.
pub struct Taken(Option<(Arc<Rooms>, Key)>);

impl Taken {
    pub fn new(rooms: &Arc<Rooms>, key: &Key) -> Self {
        Self(Some((rooms.clone(), key.clone())))
    }

    /// The request says itself what becomes of them.
    pub fn lets_go(mut self) {
        self.0 = None;
    }
}

impl Drop for Taken {
    fn drop(&mut self) {
        if let Some((rooms, key)) = self.0.take() {
            rooms.end(&key.0, Some(&key.1), true);
        }
    }
}

/// Where a request notes what goes on beside its chat.
pub struct Showing {
    pub rooms: Arc<Rooms>,
    pub key: Key,
    pub room: Arc<Room>,
}

impl Showing {
    pub fn shows(&self, tasks: &[Task]) {
        self.rooms.shows(&self.key, &self.room, tasks.to_vec());
    }
}

/// What the file of a profile holds, by chat.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
struct Written {
    #[serde(default)]
    running: Vec<Task>,
    /// Those that were cut, until the chat's next request heard of it.
    #[serde(default)]
    cut: Vec<Task>,
    /// News that wait for that request.
    #[serde(default)]
    news: Vec<String>,
}

type File = BTreeMap<String, Written>;

/// Those of all chats.
#[derive(Default)]
pub struct Rooms {
    /// Where the folders of the profiles are.
    root: OnceLock<PathBuf>,
    hears: OnceLock<Box<dyn Hears>>,
    open: Mutex<HashMap<Key, Arc<Room>>>,
    /// News for the next request of a chat.
    waiting: Mutex<HashMap<Key, Vec<String>>>,
    file: Mutex<()>,
}

fn held<T>(what: &Mutex<T>) -> MutexGuard<'_, T> {
    what.lock().unwrap_or_else(PoisonError::into_inner)
}

/// What a line of the engine between two requests says: what runs, and what is new.
pub fn between(line: &[u8]) -> Option<(Vec<Task>, Vec<String>)> {
    #[derive(Deserialize)]
    struct Said {
        r#type: String,
        #[serde(default)]
        tasks: Vec<Task>,
        #[serde(default)]
        news: Vec<String>,
    }
    let said: Said = serde_json::from_slice(line).ok()?;
    (said.r#type == "tasks").then_some((said.tasks, said.news))
}

fn save(path: &Path, text: &[u8]) -> std::io::Result<()> {
    let staged = path.with_extension("tmp");
    fs::write(&staged, text)?;
    fs::rename(&staged, path)
}

impl Rooms {
    /// Begins with what the server before this one left, all of which was cut. It is told with the next
    /// request of each chat. `root` holds the folders of the profiles.
    pub fn begins(&self, root: &Path, hears: Box<dyn Hears>) {
        let _ = (self.root.set(root.to_owned()), self.hears.set(hears)); // Once.
        for folder in fs::read_dir(root).into_iter().flatten().flatten() {
            if let Ok(profile) = folder.file_name().into_string()
                && folder.path().join(FILE).is_file()
            {
                self.reads(&profile);
            }
        }
    }

    fn reads(&self, profile: &str) {
        let news = self.change(profile, |file| {
            let mut news = Vec::new();
            for (session, of) in file {
                let running = std::mem::take(&mut of.running);
                of.cut.extend(running);
                if !of.news.is_empty() {
                    news.push((session.clone(), of.news.clone()));
                }
            }
            news
        });
        let mut waiting = held(&self.waiting);
        for (session, news) in news.unwrap_or_default() {
            waiting.insert((profile.to_owned(), session), news);
        }
    }

    fn change<T>(&self, profile: &str, change: impl FnOnce(&mut File) -> T) -> Option<T> {
        let path = self.root.get()?.join(profile).join(FILE);
        let _one = held(&self.file);
        let read = fs::read(&path).unwrap_or_default();
        let mut file: File = serde_json::from_slice(&read).unwrap_or_default();
        let before = file.clone();
        let done = change(&mut file);
        file.retain(|_, of| *of != Written::default());
        if file != before {
            let written = if file.is_empty() {
                fs::remove_file(&path)
            } else {
                save(&path, json!(file).to_string().as_bytes())
            };
            if let Err(error) = written {
                let words = "What runs beside the chats could not be written down";
                Log::new(Level::Warning, "web.tasks.unwritten", words)
                    .code("account", profile)
                    .error(error.kind())
                    .write();
            }
        }
        Some(done)
    }

    fn writes(&self, (profile, session): &Key, tasks: &[Task]) {
        // The line and the time change all the while and say nothing after a restart.
        let kept = tasks.iter().map(|task| Task {
            id: task.id.clone(),
            command: task.command.clone(),
            ..Task::default()
        });
        let kept: Vec<_> = kept.collect();
        self.change(profile, |file| {
            file.entry(session.clone()).or_default().running = kept;
        });
    }

    /// What of a chat runs, and what was cut.
    pub fn of(&self, key: &Key) -> (Vec<Task>, Vec<Task>) {
        let room = held(&self.open).get(key).cloned();
        let running = room.map(|room| room.tasks()).unwrap_or_default();
        let cut = self.change(&key.0, |file| file.get(&key.1).map(|of| of.cut.clone()));
        (running, cut.flatten().unwrap_or_default())
    }

    pub fn stop(&self, key: &Key, id: &str) -> bool {
        let room = held(&self.open).get(key).cloned();
        room.is_some_and(|room| {
            let is_there = room.tasks().iter().any(|task| task.id == id);
            is_there && room.orders.send(Order::Stop(id.to_owned())).is_ok()
        })
    }

    /// Ends the commands of an account, or of one of its chats. Its next request hears of it, if one may
    /// still come.
    pub fn end(&self, profile: &str, session: Option<&str>, is_told: bool) {
        let mut open = held(&self.open);
        let of = |key: &Key| key.0 == profile && session.is_none_or(|session| key.1 == session);
        let ended: Vec<_> = open.extract_if(|key, _| of(key)).collect();
        drop(open);
        for (_, room) in &ended {
            let _ = room.orders.send(Order::End);
        }
        self.change(profile, |file| {
            let chats = file.iter_mut();
            for (_, written) in chats.filter(|(name, _)| session.is_none_or(|it| it == *name)) {
                let running = std::mem::take(&mut written.running);
                written.cut.extend(running);
                if !is_told {
                    written.cut.clear();
                    written.news.clear();
                }
            }
        });
        if !is_told {
            held(&self.waiting).retain(|key, _| !of(key));
        }
    }

    /// Ends all of them: the server stops.
    pub fn end_all(&self) {
        let profiles: Vec<_> = held(&self.open).keys().map(|key| key.0.clone()).collect();
        for profile in profiles {
            self.end(&profile, None, true);
        }
    }

    /// News that the chat's next request takes along.
    pub fn waits(&self, key: &Key, news: Vec<String>) {
        let mut waiting = held(&self.waiting);
        let all = waiting.entry(key.clone()).or_default();
        all.extend(news);
        let all = all.clone();
        drop(waiting);
        self.change(&key.0, |file| {
            file.entry(key.1.clone()).or_default().news = all;
        });
    }

    /// What a request of this chat begins with, once: what waited, and what was cut meanwhile.
    pub fn news(&self, key: &Key) -> Vec<String> {
        let mut news = held(&self.waiting).remove(key).unwrap_or_default();
        let cut = self.change(&key.0, |file| {
            let of = file.get_mut(&key.1)?;
            of.news.clear();
            Some(std::mem::take(&mut of.cut))
        });
        for task in cut.flatten().unwrap_or_default() {
            let words = CUT.words().replace("{id}", &task.id);
            news.push(words.replace("{command}", &task.command));
        }
        news
    }

    /// Whether another chat of the account may keep commands.
    pub fn has_room(&self, key: &Key) -> bool {
        let open = held(&self.open);
        let others = open.iter().filter(|(of, _)| of.0 == key.0 && *of != key);
        others.filter(|(_, room)| !room.tasks().is_empty()).count() < MOST
    }

    /// The engine whose commands go on in this chat, for its next request. It has to see the same files:
    /// where the user shut more since, its commands end.
    pub async fn takes(&self, key: &Key, now: &Prepared) -> Option<Stays> {
        let room = held(&self.open).get(key).cloned()?;
        let (gives, given) = oneshot::channel();
        room.orders.send(Order::Leave(gives)).ok()?;
        let Ok(given) = tokio::time::timeout(LEAVES, given).await else {
            // It hangs. Another room takes its place, so nobody could end it later.
            self.end(&key.0, Some(&key.1), true);
            return None;
        };
        let stays = given.ok()?;
        // A name is shut before there is a file of it.
        if stays.prepared.sees != now.sees || stays.prepared.shut != now.shut {
            self.end(&key.0, Some(&key.1), true);
            ends(stays).await;
            return None;
        }
        Some(stays)
    }

    /// Tells news once no request is there to take them in.
    pub fn tells(&self, key: &Key, news: Vec<String>) {
        if news.is_empty() {
            return;
        }
        match self.hears.get() {
            Some(hears) => hears.news(key, news),
            None => self.waits(key, news),
        }
    }

    /// Notes what a request's own commands do beside it.
    pub fn shows(&self, key: &Key, room: &Arc<Room>, tasks: Vec<Task>) {
        let of = |tasks: &[Task]| tasks.iter().map(|it| it.id.clone()).collect::<Vec<_>>();
        let is_other = of(&room.tasks()) != of(&tasks);
        if is_other {
            self.writes(key, &tasks);
            if !tasks.is_empty() {
                held(&self.open).insert(key.clone(), room.clone());
            }
        }
        room.shows(tasks);
    }

    /// Keeps an engine after its request until its last command is over.
    pub fn keeps(self: &Arc<Self>, key: Key, stays: Stays) {
        held(&self.open).insert(key.clone(), stays.room.clone());
        let rooms = self.clone();
        tokio::spawn(async move { rooms.tends(&key, stays).await });
    }

    /// Whether the room is still the one of its chat: whoever ended it took it out.
    fn leaves(&self, key: &Key, room: &Arc<Room>) {
        let mut open = held(&self.open);
        if open.get(key).is_some_and(|now| Arc::ptr_eq(now, room)) {
            open.remove(key);
            drop(open);
            self.writes(key, &[]);
        }
    }

    async fn tends(&self, key: &Key, mut stays: Stays) {
        stays.engine.output.may_be_silent(true);
        let mut asks = tokio::time::interval(ASKS);
        loop {
            tokio::select! {
                biased;
                // First, so that no command that prints without end keeps it from being asked.
                _ = asks.tick() => {
                    if let Some(why) = self.hears.get().and_then(|hears| hears.ends(&key.0)) {
                        self.end(&key.0, None, why == Why::Closed);
                        break;
                    }
                }
                order = stays.orders.recv() => match order {
                    Some(Order::Stop(id)) => {
                        let line = format!("{}\n", json!({"type": "stop_task", "id": id}));
                        if stays.engine.input.write(line.as_bytes()).await.is_err() {
                            break;
                        }
                    }
                    Some(Order::Leave(gives)) => {
                        stays.engine.output.may_be_silent(false);
                        // Whoever asked may be gone. Then it stays here.
                        match gives.send(stays) {
                            Ok(()) => return,
                            Err(back) => stays = back,
                        }
                        stays.engine.output.may_be_silent(true);
                    }
                    Some(Order::End) | None => break,
                },
                line = stays.engine.output.next() => {
                    let Ok(Some(line)) = line else {
                        break; // Its commands went with it.
                    };
                    let Some((tasks, news)) = between(&line) else {
                        if lines::is_idle(&line) {
                            continue;
                        }
                        break;
                    };
                    let is_over = tasks.is_empty();
                    self.shows(key, &stays.room, tasks);
                    self.tells(key, news);
                    if is_over {
                        self.leaves(key, &stays.room);
                        return ends(stays).await;
                    }
                }
            }
        }
        if !stays.room.tasks().is_empty() && held(&self.open).contains_key(key) {
            self.end(&key.0, Some(&key.1), true); // It broke, and what it ran was cut.
        }
        ends(stays).await;
    }
}

/// Ends an engine with its sandbox and all that runs in it.
pub async fn ends(stays: Stays) {
    let Stays {
        engine,
        network,
        clock,
        log,
        prepared,
        ..
    } = stays;
    network.shut();
    drop(clock);
    let has_ended = engine.end().await;
    log.close().await;
    drop(prepared);
    if !has_ended {
        stays_behind();
    }
}

/// Notes a sandbox that was not seen to end.
pub fn stays_behind() {
    let words = "The engine's sandbox did not end";
    Log::new(Level::Error, "sandbox.ended", words).write();
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::runs::files::Scratch;

    struct Nobody;

    impl Hears for Nobody {
        fn news(&self, _: &Key, _: Vec<String>) {}

        fn ends(&self, _: &str) -> Option<Why> {
            None
        }
    }

    fn task(id: &str) -> Task {
        Task {
            id: id.to_owned(),
            command: format!("make {id}"),
            line: "Compiling".to_owned(),
            seconds: 3,
        }
    }

    fn rooms(state: &Scratch) -> Rooms {
        let rooms = Rooms::default();
        rooms.begins(&state.0, Box::new(Nobody));
        rooms
    }

    fn key(profile: &str, session: &str) -> Key {
        (profile.to_owned(), session.to_owned())
    }

    fn state() -> Scratch {
        let state = Scratch::new();
        for profile in ["one", "two"] {
            fs::create_dir_all(state.0.join(profile)).unwrap();
        }
        state
    }

    #[test]
    fn what_a_restart_cut_is_shown_and_told_once() {
        let state = state();
        let (mine, other) = (key("one", "a"), key("one", "b"));
        let before = rooms(&state);
        let (room, _orders) = Room::new();
        before.shows(&mine, &room, vec![task("b1"), task("b2")]);
        assert_eq!(before.of(&mine), (vec![task("b1"), task("b2")], vec![]));
        assert_eq!(before.of(&other), (vec![], vec![]));
        before.shows(&mine, &room, vec![task("b2")]);

        let after = rooms(&state);
        let (running, cut) = after.of(&mine);
        assert_eq!((running.len(), cut.len()), (0, 1));
        assert_eq!(
            (&*cut[0].id, &*cut[0].command, &*cut[0].line),
            ("b2", "make b2", "")
        );
        assert_eq!(after.news(&other), [""; 0]);
        let news = after.news(&mine);
        assert!(news.len() == 1 && news[0].contains("b2") && news[0].contains("make b2"));
        assert_eq!(after.news(&mine), [""; 0]);
        assert_eq!(after.of(&mine), (vec![], vec![]));
        assert!(!state.0.join("one").join(FILE).exists());
    }

    #[test]
    fn news_that_wait_outlive_a_restart_and_go_with_a_deleted_chat() {
        let state = state();
        let (mine, other) = (key("one", "a"), key("one", "b"));
        let before = rooms(&state);
        before.waits(&mine, vec!["b1 ended.".to_owned()]);
        before.waits(&mine, vec!["b2 ended.".to_owned()]);
        before.waits(&other, vec!["b3 ended.".to_owned()]);
        let after = rooms(&state);
        after.end("one", Some("b"), false);
        assert_eq!(after.news(&other), [""; 0]);
        assert_eq!(after.news(&mine), ["b1 ended.", "b2 ended."]);
        assert_eq!(rooms(&state).news(&mine), [""; 0]);
        assert!(!state.0.join("one").join(FILE).exists());
    }

    #[test]
    fn a_request_that_comes_to_nothing_leaves_no_command_listed() {
        let state = state();
        let rooms = Arc::new(rooms(&state));
        let of = key("one", "a");
        let (room, _orders) = Room::new();
        rooms.shows(&of, &room, vec![task("b1")]);
        Taken::new(&rooms, &of).lets_go();
        assert_eq!(rooms.of(&of).0.len(), 1);
        drop(Taken::new(&rooms, &of));
        let (running, cut) = rooms.of(&of);
        assert_eq!((running.len(), cut.len()), (0, 1));
        assert!(!rooms.stop(&of, "b1"));
    }

    #[test]
    fn commands_end_with_their_chat_or_account() {
        let state = state();
        let rooms = rooms(&state);
        let mut held = Vec::new();
        for (profile, session) in [("one", "a"), ("one", "b"), ("two", "a")] {
            let (room, orders) = Room::new();
            rooms.shows(&key(profile, session), &room, vec![task("b1")]);
            held.push((room, orders));
        }
        assert!(!rooms.stop(&key("one", "a"), "b2") && !rooms.stop(&key("one", "c"), "b1"));
        assert!(rooms.stop(&key("one", "a"), "b1"));
        assert!(matches!(held[0].1.try_recv(), Ok(Order::Stop(id)) if id == "b1"));
        // A deleted chat has nobody to tell.
        rooms.end("one", Some("a"), false);
        assert!(matches!(held[0].1.try_recv(), Ok(Order::End)));
        assert_eq!(rooms.news(&key("one", "a")), [""; 0]);
        rooms.end("one", None, true);
        assert!(matches!(held[1].1.try_recv(), Ok(Order::End)));
        assert_eq!(rooms.news(&key("one", "b")).len(), 1);
        assert!(held[2].1.try_recv().is_err());
        assert_eq!(rooms.of(&key("two", "a")).0, [task("b1")]);
    }

    #[test]
    fn an_account_keeps_commands_in_so_many_chats() {
        let state = state();
        let rooms = rooms(&state);
        let mut held = Vec::new();
        for session in ["a", "b", "c"] {
            assert!(rooms.has_room(&key("one", session)));
            let (room, orders) = Room::new();
            rooms.shows(&key("one", session), &room, vec![task("b1")]);
            held.push((room, orders));
        }
        assert!(rooms.has_room(&key("one", "a")) && rooms.has_room(&key("two", "a")));
        assert!(!rooms.has_room(&key("one", "d")));
        held[0].0.shows(vec![]);
        assert!(rooms.has_room(&key("one", "d")));
    }
}
