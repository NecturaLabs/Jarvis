//! The messages of an account that wait for the reply before them, in a file
//! of its profile.
//!
//! They are kept for each chat, in order, and outlive the page and a restart. The browser session that
//! queued one is never written down: after a restart a message has none, and only someone who sends it
//! by hand starts it.

use std::{
    collections::HashMap,
    path::{Path, PathBuf},
    sync::{Mutex, MutexGuard, PoisonError},
    time::{SystemTime, UNIX_EPOCH},
};

use jarvis_contracts::{Json, LIMITS, is_effort};
use jarvis_engine::agent::{news_of, woken, woken_by};
use jarvis_local::shortened;
use jarvis_program::{
    log::{Event, Level},
    pyjson,
};
use jiff::tz::TimeZone;
use serde::Serialize;
use serde_json::{Value, json};

use super::files;
use crate::{
    api::is_id,
    shown::as_kept,
    store::{hex, random},
    words::{split, strip},
};

const WAITING: Json = LIMITS.at("queue");
/// What a chat holds, and all chats of an account.
const MOST: usize = WAITING.at("chat").whole();
const MOST_IN_ALL: usize = WAITING.at("account").whole();
/// The lines for the files that go with a message come on top of its words.
const LONGEST: usize = LIMITS.at("run").at("words").whole();
const MOST_PICTURES: usize = LIMITS.at("picture").at("per_message").whole();
const VERSION: u64 = 1;

/// What an entry of the queue does.
#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Kind {
    #[default]
    Message,
    /// Sums up the chat so far.
    Compact,
    /// Nobody sent it: a command beside the chat has something to tell. Its text is `agent::woken`.
    Woken,
}

/// A message that waits, and how its reply is made.
#[derive(Clone, Debug, Default, PartialEq, Serialize)]
pub struct Queued {
    pub text: String,
    pub id: String,
    /// When it was queued, in milliseconds.
    pub at: i64,
    pub speak: bool,
    pub opus: bool,
    pub effort: String,
    /// Where the user is who sent it, or "" for where this computer is.
    #[serde(skip_serializing_if = "String::is_empty")]
    pub timezone: String,
    /// The owner sent it.
    pub web_owner: bool,
    /// The browser session that queued it.
    #[serde(skip)]
    pub session: String,
    pub kind: Kind,
    /// It goes before those that only wait.
    pub priority: bool,
    pub images: Vec<String>,
}

impl Queued {
    pub fn new(text: String) -> anyhow::Result<Self> {
        let since = SystemTime::now().duration_since(UNIX_EPOCH);
        Ok(Self {
            text,
            id: hex(&random::<16>()?),
            at: since.map_or(0, |since| i64::try_from(since.as_millis()).unwrap_or(0)),
            ..Self::default()
        })
    }

    /// The entry as someone sends it by hand who is signed in now. One that has a session keeps it.
    pub fn selected(self, session: &str, is_owner: bool) -> Self {
        if !self.session.is_empty() {
            return self;
        }
        Self {
            session: session.to_owned(),
            web_owner: self.web_owner && is_owner,
            ..self
        }
    }

    /// What a page is told of it.
    pub fn shown(&self) -> Value {
        let mut shown = json!({
            "id": self.id,
            "text": request_words(&self.text, self.images.len()).0,
        });
        if self.kind != Kind::Message {
            shown["kind"] = json!(self.kind);
        }
        if let Some(news) = woken_by(&self.text) {
            shown["text"] = news.into();
        }
        shown
    }

    pub fn read(raw: &Value) -> Option<Self> {
        let words = |name| raw.get(name)?.as_str();
        let flag = |name| raw.get(name)?.as_bool();
        let images = match raw.get("images") {
            None => Vec::new(),
            Some(images) => {
                let images = images.as_array()?.iter();
                let read = images.map(|image| image.as_str().filter(|id| is_id(id)));
                read.map(|id| id.map(str::to_owned))
                    .collect::<Option<Vec<_>>>()?
            }
        };
        let kind = match raw.get("kind").map(Value::as_str) {
            None | Some(Some("message")) => Kind::Message,
            Some(Some("compact")) => Kind::Compact,
            Some(Some("woken")) => Kind::Woken,
            Some(_) => return None,
        };
        let text = words("text")?;
        let is_empty = strip(text).is_empty() && images.is_empty();
        let is_odd = match kind {
            Kind::Message => false,
            Kind::Compact => !images.is_empty() || !is_compact(text),
            Kind::Woken => !images.is_empty() || news_of(text).is_none(),
        };
        if is_empty || is_odd || text.chars().count() > LONGEST || images.len() > MOST_PICTURES {
            return None;
        }
        Some(Self {
            text: text.to_owned(),
            id: words("id").filter(|id| is_id(id))?.to_owned(),
            at: raw.get("at")?.as_i64()?,
            speak: flag("speak")?,
            opus: flag("opus")?,
            effort: words("effort")
                .filter(|effort| effort.is_empty() || is_effort(effort))?
                .to_owned(),
            timezone: known_zone(words("timezone").unwrap_or_default()).to_owned(),
            web_owner: flag("web_owner")?,
            session: String::new(),
            kind,
            priority: raw.get("priority") == Some(&Value::Bool(true)),
            images,
        })
    }
}

/// The name of a time zone, or "" for one that is in no zone database.
pub fn known_zone(name: &str) -> &str {
    let is_named = |byte: u8| byte.is_ascii_alphanumeric() || b"/_+-".contains(&byte);
    let is_known =
        (1..=64).contains(&name.len()) && name.bytes().all(is_named) && TimeZone::get(name).is_ok();
    if is_known { name } else { "" }
}

/// Whether someone typed the command that sums up a chat.
pub fn is_compact(words: &str) -> bool {
    split(words).next() == Some("/compact")
}

/// How a request reads in the chat and to the model, with words for pictures that came alone.
pub fn request_words(words: &str, pictures: usize) -> (String, String) {
    let (shown, asked) = match (words, pictures) {
        ("", 1) => ("[Image]".to_owned(), "What is in this picture?"),
        ("", many) => (format!("[{many} images]"), "What is in these pictures?"),
        (words, _) => (words.to_owned(), words),
    };
    (shown, asked.to_owned())
}

/// The notices that were joined to one text.
fn notices(told: &str) -> impl Iterator<Item = &str> {
    let begins = told.match_indices("\n\nBackground command b");
    let begins: Vec<_> = begins.map(|(at, _)| at).collect();
    let from = std::iter::once(0).chain(begins.clone().into_iter().map(|at| at + 2));
    let to = begins.into_iter().chain([told.len()]);
    from.zip(to)
        .map(|(from, to)| &told[from..to])
        .collect::<Vec<_>>()
        .into_iter()
}

/// What a turn begins with that tells all of them. Each is as long as there is room for.
fn told(mut news: &[&str]) -> String {
    let mut most = LONGEST;
    loop {
        let short: Vec<_> = news.iter().map(|notice| shortened(notice, most)).collect();
        let text = woken(&short.join("\n\n"));
        // A `<` takes four characters there.
        if text.chars().count() <= LONGEST {
            return text;
        }
        if most > 200 {
            most = most * 3 / 4;
        } else {
            news = news.get(1..).unwrap_or_default(); // Only of hundreds that nobody took.
        }
    }
}

/// The chat or the account holds as many as it may.
#[derive(Debug, PartialEq)]
pub struct Full;

/// Where a new entry goes.
#[derive(Clone, Copy, Default)]
pub enum Place {
    #[default]
    Last,
    /// First, but after one that goes before the others when this one does not.
    First,
    /// Where it was before the page took it out.
    At(usize),
}

#[derive(Debug, PartialEq)]
struct Chat {
    id: String,
    items: Vec<Queued>,
    /// Its last reply failed: it waits until someone sends one by hand.
    is_held: bool,
}

#[derive(Default)]
struct Account {
    chats: Vec<Chat>,
    /// What a request took and no other file has yet, by its chat. The file has it first in that chat,
    /// so that a crash loses none of it. No page sees it as waiting.
    taken: Vec<(String, Queued)>,
}

#[derive(Default)]
struct State {
    /// What was read of each account, once it was needed.
    accounts: HashMap<String, Account>,
    /// The chats of each account whose next message was taken out and does not run yet.
    starting: HashMap<String, Vec<String>>,
    /// What each running request took out, by account and request.
    sent: HashMap<(String, String), Queued>,
}

/// Every account's messages that wait.
pub struct Queues {
    /// The service's state folder.
    root: PathBuf,
    state: Mutex<State>,
}

impl Queues {
    pub fn new(root: PathBuf) -> Self {
        Self {
            root,
            state: Mutex::default(),
        }
    }

    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn file(&self, profile: &str) -> PathBuf {
        self.root.join("queues").join(format!("{profile}.json"))
    }

    fn look<T>(&self, profile: &str, look: impl FnOnce(&mut Vec<Chat>) -> T) -> T {
        self.look_at_all(profile, |account| look(&mut account.chats))
    }

    fn look_at_all<T>(&self, profile: &str, look: impl FnOnce(&mut Account) -> T) -> T {
        let mut state = self.lock();
        let read = || Account {
            chats: read(&self.file(profile)),
            taken: Vec::new(),
        };
        look(
            state
                .accounts
                .entry(profile.to_owned())
                .or_insert_with(read),
        )
    }

    /// Changes what waits, and keeps it when `change` says that it did.
    fn change<T>(
        &self,
        profile: &str,
        change: impl FnOnce(&mut Vec<Chat>) -> Option<T>,
    ) -> Option<T> {
        self.change_all(profile, |account| change(&mut account.chats))
    }

    fn change_all<T>(
        &self,
        profile: &str,
        change: impl FnOnce(&mut Account) -> Option<T>,
    ) -> Option<T> {
        self.look_at_all(profile, |account| {
            let done = change(account)?;
            if save(&self.file(profile), account).is_err() {
                let what = "Could not save a queue of messages";
                Event::new(Level::Error, "web.queue.unsaved", what).write();
            }
            Some(done)
        })
    }

    /// A chat's queue as a page shows it.
    pub fn view(&self, profile: &str, chat: &str) -> Value {
        self.look(profile, |chats| {
            let found = chats.iter().find(|found| found.id == chat);
            let items = found.map_or(&[][..], |found| &found.items);
            json!({
                "items": items.iter().map(Queued::shown).collect::<Vec<_>>(),
                "held": found.is_some_and(|found| found.is_held && !found.items.is_empty()),
            })
        })
    }

    /// Whether the chat has messages that go out when its reply ends.
    pub fn has(&self, profile: &str, chat: &str) -> bool {
        self.look(profile, |chats| {
            chats.iter().any(|found| found.id == chat && found.sends())
        })
    }

    /// Whether a request is about to start in the chat.
    pub fn expects(&self, profile: &str, chat: &str) -> bool {
        let state = self.lock();
        let starting = state.starting.get(profile);
        let is_starting = starting.is_some_and(|chats| chats.iter().any(|id| id == chat));
        drop(state);
        is_starting || self.has(profile, chat)
    }

    pub fn add(&self, profile: &str, chat: &str, item: Queued, place: Place) -> Result<(), Full> {
        let added = self.change(profile, |chats| put(chats, chat, item, place));
        added.ok_or(Full)
    }

    /// Has a turn begin for news, behind all that the user sent. One that waits already tells them, too.
    /// `item` says how that turn is made.
    pub fn tells(
        &self,
        profile: &str,
        chat: &str,
        mut item: Queued,
        news: &[String],
    ) -> Result<(), Full> {
        let before = self.take_news(profile, chat);
        let before = before.iter().flat_map(|told| notices(told));
        let all: Vec<_> = before.chain(news.iter().map(String::as_str)).collect();
        item.text = told(&all);
        item.kind = Kind::Woken;
        self.add(profile, chat, item, Place::Last)
    }

    /// Takes the news that wait for a turn of their own: a message of the user takes them along.
    pub fn take_news(&self, profile: &str, chat: &str) -> Vec<String> {
        let taken = self.change(profile, |chats| {
            let found = named(chats, chat)?;
            let woken = found.items.extract_if(.., |item| item.kind == Kind::Woken);
            let news: Vec<_> = woken.filter_map(|item| news_of(&item.text)).collect();
            if found.items.is_empty() {
                chats.retain(|found| found.id != chat);
            }
            (!news.is_empty()).then_some(news)
        });
        taken.unwrap_or_default()
    }

    /// Keeps an entry for the request that takes it, until another file has it (`let_go`).
    pub fn lend(&self, profile: &str, chat: &str, item: Queued) {
        self.change_all(profile, |account| {
            account.taken.push((chat.to_owned(), item));
            Some(())
        });
    }

    /// Forgets entries that were taken: another file has them, or nobody wants them any more.
    pub fn let_go(&self, profile: &str, ids: &[String]) {
        self.change_all(profile, |account| account.lets_go(ids).then_some(()));
    }

    /// Changes the words of an entry that was taken.
    pub fn reword(&self, profile: &str, id: &str, words: &str) {
        self.change_all(profile, |account| {
            let (_, item) = account.taken.iter_mut().find(|(_, item)| item.id == id)?;
            words.clone_into(&mut item.text);
            Some(())
        });
    }

    /// Puts what a request did not get done first in its chat, one after the other, and holds the
    /// queue in the same step when the request failed. It lets go of all it `took`. Returns how many
    /// there was no room for.
    pub fn give_back(
        &self,
        profile: &str,
        chat: &str,
        items: Vec<Queued>,
        took: &[String],
        holds: bool,
    ) -> usize {
        let lost = self.change_all(profile, |account| {
            if !account.lets_go(took) && items.is_empty() && !holds {
                return None;
            }
            let chats = &mut account.chats;
            let put = |item| put(chats, chat, item, Place::First);
            let lost = items.into_iter().map(put).filter(Option::is_none).count();
            if let Some(found) = named(chats, chat).filter(|_| holds) {
                found.is_held = true;
            }
            Some(lost)
        });
        lost.unwrap_or(0)
    }

    /// Each chat with messages that wait, its first message and how many there are. The chat whose
    /// first was queued last comes first.
    pub fn waiting(&self, profile: &str) -> Vec<(String, Queued, usize)> {
        let mut found: Vec<_> = self.look(profile, |chats| {
            let first = |chat: &Chat| {
                let first = chat.items.first()?.clone();
                Some((chat.id.clone(), first, chat.items.len()))
            };
            chats.iter().filter_map(first).collect()
        });
        found.sort_by_key(|(_, first, _)| std::cmp::Reverse(first.at));
        found
    }

    /// Changes a message's words. A command stays one.
    pub fn edit(&self, profile: &str, chat: &str, id: &str, words: &str) -> bool {
        let edited = self.change(profile, |chats| {
            let items = &mut named(chats, chat)?.items;
            let item = items.iter_mut().find(|item| item.id == id)?;
            let is_kept = match item.kind {
                Kind::Message => true,
                Kind::Compact => is_compact(words),
                Kind::Woken => false,
            };
            if !is_kept {
                return None;
            }
            words.clone_into(&mut item.text);
            Some(())
        });
        edited.is_some()
    }

    /// Puts a message first, as someone sends it by hand. It never leaves the queue for that.
    pub fn prioritize(
        &self,
        profile: &str,
        chat: &str,
        id: &str,
        session: &str,
        is_owner: bool,
    ) -> bool {
        let moved = self.change(profile, |chats| {
            let items = &mut named(chats, chat)?.items;
            let at = items.iter().position(|item| item.id == id)?;
            let item = items.remove(at).selected(session, is_owner);
            let priority = true;
            items.insert(0, Queued { priority, ..item });
            Some(())
        });
        moved.is_some()
    }

    pub fn remove(&self, profile: &str, chat: &str, id: &str) -> Option<Queued> {
        self.change(profile, |chats| remove(chats, chat, id))
    }

    /// Takes the chat's first message to start it. Until `started`, the chat still `expects` it.
    /// With `needs_session` one that nobody signed in is known for is held where it is.
    pub fn pop(&self, profile: &str, chat: &str, needs_session: bool) -> Option<Queued> {
        {
            // Before it is taken out, so that at no moment the chat looks as if nothing came.
            let mut state = self.lock();
            let starting = state.starting.entry(profile.to_owned()).or_default();
            starting.push(chat.to_owned());
        }
        let item = self.change_all(profile, |account| {
            let chats = &mut account.chats;
            let found = named(chats, chat).filter(|found| found.sends())?;
            if needs_session && found.items[0].session.is_empty() {
                found.is_held = true;
                return Some(None);
            }
            let item = found.items.remove(0);
            if found.items.is_empty() {
                chats.retain(|found| found.id != chat);
            }
            account.taken.push((chat.to_owned(), item.clone()));
            Some(Some(item))
        });
        let item = item.flatten();
        if item.is_none() {
            self.started(profile, chat);
        }
        item
    }

    /// Takes a message to start it by hand. A held queue stays held.
    pub fn take(&self, profile: &str, chat: &str, id: &str) -> Option<Queued> {
        self.change_all(profile, |account| {
            let item = remove(&mut account.chats, chat, id)?;
            account.taken.push((chat.to_owned(), item.clone()));
            Some(item)
        })
    }

    /// The chat whose first message waits longest, of those that send.
    pub fn oldest(&self, profile: &str) -> Option<String> {
        self.look(profile, |chats| {
            let sending = chats.iter().filter(|found| found.sends());
            let first = sending.min_by_key(|found| (found.items[0].at, &found.id))?;
            Some(first.id.clone())
        })
    }

    /// The message that was taken out runs, or it was put back.
    pub fn started(&self, profile: &str, chat: &str) {
        let mut state = self.lock();
        let Some(starting) = state.starting.get_mut(profile) else {
            return;
        };
        if let Some(at) = starting.iter().position(|id| id == chat) {
            starting.remove(at);
        }
        if starting.is_empty() {
            state.starting.remove(profile);
        }
    }

    /// Remembers what a request took out, so that a failed one can give it back. One that `is_saved`
    /// has it in its own file by now.
    pub fn began(&self, profile: &str, request: &str, item: Queued, is_saved: bool) {
        if is_saved {
            self.let_go(profile, std::slice::from_ref(&item.id));
        }
        let key = (profile.to_owned(), request.to_owned());
        self.lock().sent.insert(key, item);
    }

    pub fn finished(&self, profile: &str, request: &str) -> Option<Queued> {
        let key = (profile.to_owned(), request.to_owned());
        self.lock().sent.remove(&key)
    }

    /// Holds a chat's queue, or lets it send again.
    pub fn hold(&self, profile: &str, chat: &str, holds: bool) {
        self.change(profile, |chats| {
            let found = named(chats, chat).filter(|found| found.is_held != holds)?;
            found.is_held = holds;
            if !holds && found.items.is_empty() {
                chats.retain(|found| found.id != chat);
            }
            Some(())
        });
    }

    /// Forgets the queue of a chat that was deleted. Says whether there was one.
    pub fn drop_chat(&self, profile: &str, chat: &str) -> bool {
        let dropped = self.change_all(profile, |Account { chats, taken }| {
            taken.retain(|(of, _)| of != chat);
            let at = chats.iter().position(|found| found.id == chat)?;
            chats.remove(at);
            Some(())
        });
        dropped.is_some()
    }

    /// Forgets what a browser queued that signed out, and what no browser is known for.
    pub fn drop_session(&self, profile: &str, session: &str) {
        if session.is_empty() {
            return;
        }
        self.change_all(profile, |Account { chats, taken }| {
            let stays = |item: &Queued| !item.session.is_empty() && item.session != session;
            for found in chats.iter_mut() {
                found.items.retain(stays);
            }
            taken.retain(|(_, item)| stays(item));
            chats.retain(|found| !found.items.is_empty());
            Some(())
        });
    }

    /// Forgets all of an account that was revoked.
    pub fn clear(&self, profile: &str) {
        self.change_all(profile, |account| {
            *account = Account::default();
            Some(())
        });
    }
}

impl Account {
    fn lets_go(&mut self, ids: &[String]) -> bool {
        let before = self.taken.len();
        self.taken.retain(|(_, item)| !ids.contains(&item.id));
        self.taken.len() < before
    }
}

impl Chat {
    fn sends(&self) -> bool {
        !self.is_held && !self.items.is_empty()
    }
}

/// Puts an entry in a chat's queue, unless the chat or the account holds as many as it may.
fn put(chats: &mut Vec<Chat>, chat: &str, item: Queued, place: Place) -> Option<()> {
    let in_all: usize = chats.iter().map(|chat| chat.items.len()).sum();
    let at = chats.iter().position(|found| found.id == chat);
    let held = at.map_or(0, |at| chats[at].items.len());
    if held >= MOST || in_all >= MOST_IN_ALL {
        if held == 0
            && let Some(at) = at
        {
            chats.remove(at);
        }
        return None;
    }
    let found = match at {
        Some(at) => &mut chats[at],
        None => {
            chats.push(Chat {
                id: chat.to_owned(),
                items: Vec::new(),
                is_held: false,
            });
            chats.last_mut()?
        }
    };
    let at = match place {
        Place::Last => {
            if found.items.is_empty() {
                found.is_held = false; // a new message, not one that comes back
            }
            // What the user sends goes before a turn that begins by itself, and takes its news along.
            let woken = found.items.iter().position(|item| item.kind == Kind::Woken);
            woken.unwrap_or(found.items.len())
        }
        Place::First => {
            let is_later = found.items.first().is_some_and(|first| first.priority);
            usize::from(is_later && !item.priority)
        }
        Place::At(at) => at.min(found.items.len()),
    };
    found.items.insert(at, item);
    Some(())
}

fn named<'a>(chats: &'a mut [Chat], chat: &str) -> Option<&'a mut Chat> {
    chats.iter_mut().find(|found| found.id == chat)
}

fn remove(chats: &mut Vec<Chat>, chat: &str, id: &str) -> Option<Queued> {
    let found = named(chats, chat)?;
    let at = found.items.iter().position(|item| item.id == id)?;
    let item = found.items.remove(at);
    let is_done = found.items.is_empty() && !found.is_held; // a held one waits for what comes back
    if is_done {
        chats.retain(|found| found.id != chat);
    }
    Some(item)
}

fn save(file: &Path, Account { chats, taken }: &Account) -> std::io::Result<()> {
    if chats.is_empty() && taken.is_empty() {
        return files::remove(file);
    }
    let of = |id: &str, waiting: &[Queued]| -> Vec<Value> {
        let is_there = |item: &Queued| waiting.iter().any(|other| other.id == item.id);
        let taken = taken
            .iter()
            .filter(|(chat, item)| chat == id && !is_there(item));
        let taken = taken.map(|(_, item)| item);
        taken.chain(waiting).map(|item| json!(item)).collect()
    };
    let mut kept: serde_json::Map<_, _> = chats
        .iter()
        .map(|chat| {
            let kept = json!({"held": chat.is_held, "items": of(&chat.id, &chat.items)});
            (chat.id.clone(), kept)
        })
        .collect();
    for (chat, _) in taken {
        if !kept.contains_key(chat) {
            let items = json!({"held": false, "items": of(chat, &[])});
            kept.insert(chat.clone(), items);
        }
    }
    let kept = json!({"version": VERSION, "chats": kept});
    files::write(file, pyjson::dumps(&kept).as_bytes())
}

/// What an account's file holds, as far as it can be read.
fn read(file: &Path) -> Vec<Chat> {
    let words = std::fs::read_to_string(file).unwrap_or_default();
    let kept = as_kept(&words);
    let is_known = kept.get("version").and_then(Value::as_u64) == Some(VERSION);
    let found = kept.get("chats").and_then(Value::as_object);
    let mut chats: Vec<Chat> = Vec::new();
    let mut in_all = 0;
    for (id, chat) in found.filter(|_| is_known).into_iter().flatten() {
        let items = chat.get("items").and_then(Value::as_array);
        let items = items.into_iter().flatten().filter_map(Queued::read);
        let items: Vec<_> = items.take(MOST).collect();
        if is_id(id) && !items.is_empty() && in_all + items.len() <= MOST_IN_ALL {
            in_all += items.len();
            chats.push(Chat {
                id: id.clone(),
                items,
                is_held: chat.get("held") == Some(&Value::Bool(true)),
            });
        }
    }
    chats
}

#[cfg(test)]
mod tests {
    use serde::Deserialize;

    use super::*;

    const CHAT: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";
    const OTHER: &str = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb";

    /// A state folder of its own, deleted at the end.
    struct Folder(PathBuf);

    impl Folder {
        fn new() -> Self {
            let name = format!("jarvis-web-{}", crate::store::token().unwrap());
            let folder = std::env::temp_dir().join(name);
            std::fs::create_dir_all(folder.join("queues")).unwrap();
            Self(folder)
        }

        fn queues(&self) -> Queues {
            Queues::new(self.0.clone())
        }

        fn holding(&self, words: &str) -> Queues {
            std::fs::write(self.0.join("queues/me.json"), words).unwrap();
            self.queues()
        }
    }

    impl Drop for Folder {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn item(text: &str, at: i64, session: &str) -> Queued {
        Queued {
            text: text.to_owned(),
            id: format!("{at:032x}"),
            at,
            session: session.to_owned(),
            ..Queued::default()
        }
    }

    fn words(queues: &Queues, chat: &str) -> Vec<String> {
        let view = queues.view("me", chat);
        let items = view["items"].as_array().unwrap().iter();
        items
            .map(|item| item["text"].as_str().unwrap().to_owned())
            .collect()
    }

    #[derive(Deserialize)]
    struct Case {
        kept: String,
        shown: serde_json::Map<String, Value>,
        odd: Vec<Value>,
        older: Value,
        damaged: Vec<String>,
    }

    fn case() -> Case {
        let case = include_str!("../../../../contracts/cases/queue.json");
        serde_json::from_str(case).unwrap()
    }

    #[test]
    fn news_of_all_commands_are_told_with_the_end_of_each() {
        let folder = Folder::new();
        let queues = folder.queues();
        let notice = |id: u8| {
            let (script, printed) = ("make <all>; ".repeat(900), "<line>\n".repeat(280));
            format!(
                "Background command b{id} ended with exit 1.\nCommand: {script}\nAll it printed is in \
                 /scratch/b{id}.txt. The end of it:\n{printed}error: number {id}"
            )
        };
        let tells = |at: i64, news: &[String]| {
            let item = item("", at, "s");
            assert_eq!(queues.tells("me", CHAT, item, news), Ok(()));
        };
        tells(1, &[notice(1)]);
        tells(2, &[notice(2), notice(3)]);
        // A restart reads them again.
        for queues in [&queues, &folder.queues()] {
            let news = queues.view("me", CHAT)["items"].clone();
            assert_eq!(news.as_array().unwrap().len(), 1);
            assert_eq!(news[0]["text"].as_str().unwrap().lines().count(), 3);
        }
        let told = queues.take_news("me", CHAT);
        assert!(woken(&told[0]).chars().count() <= LONGEST);
        for id in 1..=3 {
            let parts = [
                format!("Background command b{id} ended with exit 1."),
                format!("/scratch/b{id}.txt."),
                format!("error: number {id}"),
            ];
            assert!(parts.iter().all(|part| told[0].contains(part)), "{id}");
        }
        let many: Vec<_> = (0..200).map(|_| notice(4)).collect();
        assert!(
            self::told(&many.iter().map(String::as_str).collect::<Vec<_>>()).len() <= 4 * LONGEST
        );
    }

    #[test]
    fn a_message_of_full_length_waits_with_the_lines_for_its_files() {
        let folder = Folder::new();
        let characters = LIMITS.at("message").at("characters").whole();
        let files = LIMITS.at("attachment").at("per_message").whole();
        let line = jarvis_contracts::TEXTS.at("attachment").at("line").words();
        let line = line.replace("{path}", &format!("attachments/{}", "n".repeat(255)));
        let text = format!(
            "{}\n\n{}",
            "w".repeat(characters),
            vec![line; files].join("\n")
        );
        let queues = folder.queues();
        assert_eq!(
            queues.add("me", CHAT, item(&text, 1, "s"), Place::Last),
            Ok(())
        );
        assert_eq!(words(&folder.queues(), CHAT), [text]);
    }

    #[test]
    fn what_waits_is_kept_as_both_servers_read_it() {
        let (case, folder) = (case(), Folder::new());
        let queues = folder.holding(&case.kept);
        for (chat, shown) in &case.shown {
            assert_eq!(&queues.view("me", chat), shown);
        }
        assert!(queues.edit("me", CHAT, &format!("{:032x}", 3), "/compact the plan"));
        let kept = std::fs::read_to_string(queues.file("me")).unwrap();
        assert_eq!(kept, case.kept);
        for words in &case.damaged {
            assert!(folder.holding(words).waiting("me").is_empty(), "{words}");
        }
        for odd in &case.odd {
            let kept = json!({CHAT: {"held": false, "items": [odd, case.older]}});
            let kept = json!({"version": 1, "chats": kept});
            let waiting = folder.holding(&kept.to_string()).waiting("me");
            assert_eq!(waiting.len(), 1, "{odd}");
            assert_eq!(
                (waiting[0].2, &json!(waiting[0].1.id)),
                (1, &case.older["id"])
            );
        }
        let many = |n: i32| {
            let mut item = case.older.clone();
            item["id"] = json!(format!("{n:032x}"));
            item
        };
        let full = json!({"items": (0..25).map(many).collect::<Vec<_>>()});
        let kept = json!({CHAT: full, OTHER: full, "c".repeat(32): full});
        let kept = json!({"version": 1, "chats": kept});
        let waiting = folder.holding(&kept.to_string()).waiting("me");
        let found: Vec<_> = waiting
            .iter()
            .map(|(chat, _, count)| (&**chat, *count))
            .collect();
        assert_eq!(found, [(CHAT, MOST), (OTHER, MOST)]);
    }

    #[test]
    fn half_a_letter_costs_only_itself() {
        let kept = case().kept.replace("message 2", "x");
        let odd = kept.replacen(
            "Gr\\u00fc\\u00dfe",
            r"\ud83d a \\ud83d \udc00 \ud83d\ud83d\ude42",
            1,
        );
        assert_ne!(kept, odd);
        let folder = Folder::new();
        let queues = folder.holding(&odd);
        assert_eq!(
            words(&queues, OTHER)[0],
            "\u{fffd} a \\ud83d \u{fffd} \u{fffd}🙂 🙂"
        );
        assert_eq!(words(&queues, CHAT).len(), 1);
        for end in ["\\", "\\u", "\\ud83", "\\ud83d", "a\\\""] {
            as_kept(end); // no end of it breaks anything
        }
    }

    #[test]
    fn messages_go_out_in_order_and_the_urgent_one_first() {
        let folder = Folder::new();
        let queues = folder.queues();
        for (text, at) in [("one", 1), ("two", 2)] {
            queues
                .add("me", CHAT, item(text, at, "s"), Place::Last)
                .unwrap();
        }
        let urgent = Queued {
            priority: true,
            ..item("now", 3, "s")
        };
        queues.add("me", CHAT, urgent, Place::First).unwrap();
        queues
            .add("me", CHAT, item("back", 4, "s"), Place::First)
            .unwrap();
        queues
            .add("me", CHAT, item("last", 5, "s"), Place::At(99))
            .unwrap();
        queues
            .add("me", CHAT, item("third", 6, "s"), Place::At(2))
            .unwrap();
        assert_eq!(
            words(&queues, CHAT),
            ["now", "back", "third", "one", "two", "last"]
        );
        assert!(queues.prioritize("me", CHAT, &format!("{:032x}", 2), "s", false));
        assert_eq!(queues.pop("me", CHAT, true).unwrap().text, "two");
        assert!(queues.expects("me", CHAT));
        assert_eq!(
            queues
                .remove("me", CHAT, &format!("{:032x}", 1))
                .unwrap()
                .text,
            "one"
        );
        assert_eq!(queues.remove("me", CHAT, &format!("{:032x}", 1)), None);
        // What is kept is the same for the next start, but for who queued it.
        let again = folder.queues();
        let mut kept = vec!["two".to_owned()]; // it was taken, and nothing else has it yet
        kept.extend(words(&queues, CHAT));
        assert_eq!(words(&again, CHAT), kept);
        assert_eq!(again.pop("me", CHAT, true), None);
        assert_eq!(again.view("me", CHAT)["held"], true);
        assert!(!again.has("me", CHAT) && !again.expects("me", CHAT));
        assert_eq!(again.oldest("me"), None);
    }

    #[test]
    fn each_message_has_an_id_of_its_own_and_says_when_it_came() {
        let made = [(); 2].map(|()| Queued::new("words".to_owned()).unwrap());
        assert!(
            made.iter()
                .all(|item| is_id(&item.id) && item.at > 1_700_000_000_000)
        );
        assert_ne!(made[0].id, made[1].id);
    }

    #[test]
    fn a_chat_expects_a_message_until_it_runs() {
        let folder = Folder::new();
        let queues = folder.queues();
        assert_eq!(queues.pop("me", CHAT, false), None);
        assert!(!queues.expects("me", CHAT));
        queues
            .add("me", CHAT, item("one", 1, ""), Place::Last)
            .unwrap();
        let taken = queues.pop("me", CHAT, false).unwrap();
        assert!(!queues.has("me", CHAT) && queues.expects("me", CHAT));
        let kept = |queues: &Queues| words(queues, CHAT).len();
        assert_eq!(kept(&folder.queues()), 1); // for a crash before the request has a file
        queues.began("me", "run", taken.clone(), true);
        assert!(!queues.file("me").exists());
        queues.started("me", CHAT);
        assert!(!queues.expects("me", CHAT));
        assert_eq!(queues.finished("another", "run"), None);
        assert_eq!(queues.finished("me", "run"), Some(taken));
        assert_eq!(queues.finished("me", "run"), None);
    }

    #[test]
    fn a_held_queue_waits_for_a_new_message() {
        let folder = Folder::new();
        let queues = folder.queues();
        queues
            .add("me", CHAT, item("one", 1, "s"), Place::Last)
            .unwrap();
        queues
            .add("me", OTHER, item("two", 2, "s"), Place::Last)
            .unwrap();
        queues.hold("me", CHAT, true);
        assert_eq!(queues.pop("me", CHAT, false), None);
        assert_eq!(queues.oldest("me").as_deref(), Some(OTHER));
        queues
            .add("me", CHAT, item("three", 3, "s"), Place::Last)
            .unwrap();
        assert_eq!(queues.view("me", CHAT)["held"], true);
        for at in [1, 3] {
            queues.remove("me", CHAT, &format!("{at:032x}")).unwrap();
        }
        // It is empty and still held, for one that the page puts back.
        queues
            .add("me", CHAT, item("one", 1, "s"), Place::At(0))
            .unwrap();
        assert_eq!(queues.view("me", CHAT)["held"], true);
        queues.remove("me", CHAT, &format!("{:032x}", 1)).unwrap();
        queues
            .add("me", CHAT, item("new", 4, "s"), Place::Last)
            .unwrap();
        assert!(queues.has("me", CHAT));
        queues.hold("me", CHAT, true);
        queues.hold("me", CHAT, false);
        assert!(queues.has("me", CHAT));
        let first: Vec<_> = queues.waiting("me").into_iter().map(|row| row.0).collect();
        assert_eq!(first, [CHAT, OTHER]); // the one queued last
        assert_eq!(queues.oldest("me").as_deref(), Some(OTHER));
    }

    #[test]
    fn what_a_failed_request_gives_back_is_held_in_the_same_step() {
        let folder = Folder::new();
        let queues = folder.queues();
        queues
            .add("me", CHAT, item("later", 9, "s"), Place::Last)
            .unwrap();
        let back = || vec![item("added", 2, "s"), item("sent", 1, "s")];
        assert_eq!(queues.give_back("me", CHAT, back(), &[], true), 0);
        assert_eq!(words(&queues, CHAT), ["sent", "added", "later"]);
        assert_eq!(queues.view("me", CHAT)["held"], true);
        assert_eq!(queues.oldest("me"), None);
        assert_eq!(queues.give_back("me", OTHER, back(), &[], false), 0);
        assert_eq!(queues.oldest("me").as_deref(), Some(OTHER));
        queues.give_back("me", OTHER, Vec::new(), &[], true);
        assert_eq!(queues.view("me", OTHER)["held"], true);
        let many = (0..MOST).map(|at| item("x", 9, &at.to_string())).collect();
        assert_eq!(queues.give_back("me", CHAT, many, &[], true), 3);
    }

    #[test]
    fn a_chat_and_an_account_hold_so_many() {
        let folder = Folder::new();
        let queues = folder.queues();
        let mut at = 0;
        for chat in [CHAT, OTHER] {
            for _ in 0..MOST {
                at += 1;
                queues
                    .add("me", chat, item("x", at, "s"), Place::Last)
                    .unwrap();
            }
            let more = queues.add("me", chat, item("x", 99, "s"), Place::First);
            assert_eq!(more, Err(Full));
        }
        let third = "c".repeat(32);
        assert_eq!(
            queues.add("me", &third, item("x", 99, "s"), Place::Last),
            Err(Full)
        );
        queues
            .add("you", &third, item("x", 99, "s"), Place::Last)
            .unwrap();
    }

    #[test]
    fn a_command_stays_one_and_a_message_sent_by_hand_is_that_persons() {
        let folder = Folder::new();
        let queues = folder.queues();
        let command = Queued {
            kind: Kind::Compact,
            web_owner: true,
            ..item("/compact", 1, "")
        };
        queues.add("me", CHAT, command, Place::Last).unwrap();
        let id = format!("{:032x}", 1);
        assert!(!queues.edit("me", CHAT, &id, "words"));
        assert!(queues.edit("me", CHAT, &id, "/compact\tshortly"));
        assert!(!queues.edit("me", CHAT, "none", "/compact"));
        assert!(queues.prioritize("me", CHAT, &id, "mine", false));
        let taken = queues.pop("me", CHAT, true).unwrap();
        assert_eq!((&*taken.session, taken.web_owner), ("mine", false));
        assert_eq!(taken.clone().selected("later", true), taken);
    }

    #[test]
    fn news_wait_as_one_entry_behind_what_the_user_sends() {
        let folder = Folder::new();
        let queues = folder.queues();
        let news = |text: &str, at| item(&woken(text), at, "one");
        let (first, second) = (
            "Background command b1 ended.",
            "Background command b2 <ended>.",
        );
        queues
            .tells("me", CHAT, item("", 1, "one"), &[first.to_owned()])
            .unwrap();
        queues
            .add("me", CHAT, item("Mine", 2, "one"), Place::Last)
            .unwrap();
        queues
            .tells("me", CHAT, item("", 3, "one"), &[second.to_owned()])
            .unwrap();
        let view = queues.view("me", CHAT);
        let kinds: Vec<_> = view["items"].as_array().unwrap().iter().collect();
        assert_eq!(kinds.len(), 2, "{view}");
        assert_eq!(
            (&kinds[0]["text"], &kinds[0]["kind"]),
            (&json!("Mine"), &Value::Null)
        );
        assert_eq!(kinds[1]["kind"], "woken");
        assert_eq!(kinds[1]["text"], format!("{first}\n{second}"));
        let id = kinds[1]["id"].as_str().unwrap();
        assert!(!queues.edit("me", CHAT, id, "Something else"));
        // A server that starts later reads it, and nothing else passes for one.
        let later = folder.queues();
        assert_eq!(later.view("me", CHAT)["items"], view["items"]);
        assert_eq!(
            later.take_news("me", CHAT),
            [format!("{first}\n\n{second}")]
        );
        assert_eq!(later.take_news("me", CHAT), [""; 0]);
        assert_eq!(words(&later, CHAT), ["Mine"]);
        let mut odd = json!(news(first, 4));
        odd["kind"] = "woken".into();
        assert!(Queued::read(&odd).is_some());
        odd["text"] = "Background command b1 ended.".into();
        assert!(Queued::read(&odd).is_none());
    }

    #[test]
    fn a_sign_out_a_deletion_and_a_revoked_account_forget() {
        let folder = Folder::new();
        let queues = folder.queues();
        for (at, session) in [(1, "one"), (2, "two"), (3, "")] {
            queues
                .add("me", CHAT, item(session, at, session), Place::Last)
                .unwrap();
        }
        queues
            .add("me", OTHER, item("x", 4, "one"), Place::Last)
            .unwrap();
        queues.drop_session("me", "");
        assert_eq!(words(&queues, CHAT).len(), 3);
        queues.drop_session("me", "one");
        assert_eq!(words(&queues, CHAT), ["two"]);
        assert!(!queues.drop_chat("me", OTHER));
        assert!(queues.drop_chat("me", CHAT));
        queues
            .add("me", CHAT, item("x", 5, "one"), Place::Last)
            .unwrap();
        queues.clear("me");
        assert!(queues.waiting("me").is_empty() && !queues.file("me").exists());
    }
}
