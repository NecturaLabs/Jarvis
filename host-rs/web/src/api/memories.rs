//! What an account's Jarvis keeps in mind, as the page lists and forgets it: `webchat/memories.py`.
//!
//! The memories and the standing instructions are in the account's own state folder. Each is forgotten
//! only as it was listed: one that was changed or got another number since is kept, and the page hears it.

use std::path::Path;

use http::StatusCode;
use jarvis_contracts::{Json, LIMITS, TEXTS};
use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_memory::{Error, Memory, Read, Store};
use jarvis_program::log::{Event, Level, Outcome};
use jarvis_system::names::folded;
use jarvis_tools_memory::notes;
use serde_json::{Map, Value, json};

use super::{Answer, Api, Asked, Said, files::field};
use crate::{
    query::Query,
    store::{access::Identity, inside},
    words::split,
};

const MEMORY: Json = LIMITS.at("memory");
const KEPT: usize = MEMORY.at("kept").whole();
const LISTED: usize = MEMORY.at("listed").whole();
const AT_ONCE: usize = MEMORY.at("forgotten_at_once").whole();
const LONGEST_QUERY: usize = MEMORY.at("query_characters").whole();
const SAID: Json = TEXTS.at("memories");
const STAMP: usize = 64;
const CHANGED: &str = "Updated memory";

fn no(status: StatusCode, name: &str) -> Said {
    Said::error(status, SAID.at(name).words())
}

/// The newest memories from a place in the list on, or those that match a search.
struct Listing {
    query: String,
    from: usize,
}

impl Listing {
    fn read(query: &str) -> Option<Self> {
        let query = Query::read(query, 4)?;
        let (words, from) = (field(&query, "q")?, field(&query, "offset")?);
        let from = match from {
            "" => 0,
            from if from.bytes().all(|byte| byte.is_ascii_digit()) => from.parse().ok()?,
            _ => return None,
        };
        let words = split(words).collect::<Vec<_>>().join(" ");
        (from <= KEPT).then(|| Self {
            query: words.chars().take(LONGEST_QUERY).collect(),
            from,
        })
    }

    fn of(&self, state: &Path) -> Result<Value, Error> {
        let store = Store::new(&state.join("memory.sqlite"));
        let mut found = match &*self.query {
            "" => store.newest(LISTED + 1, self.from)?,
            query => store.search(query, LISTED + 1, self.from)?,
        };
        let has_more = found.len() > LISTED;
        found.truncate(LISTED);
        Ok(json!({
            "count": store.count()?,
            "limit": KEPT,
            "query": self.query,
            "offset": self.from,
            "more": has_more,
            "memories": found.iter().map(entry).collect::<Vec<_>>(),
            "notes": if self.from == 0 { self.notes(state) } else { Vec::new() },
        }))
    }

    /// The instructions with their numbers, of a search those that share a word with it.
    fn notes(&self, state: &Path) -> Vec<Value> {
        let query = folded(&self.query);
        let words: Vec<_> = split(&query).collect();
        let notes = notes::listed(&state.join("notes.json"))
            .into_iter()
            .zip(1..);
        let is_found = |(text, _): &(String, usize)| {
            let text = folded(text);
            words.is_empty() || words.iter().any(|word| text.contains(word))
        };
        let shown = |(text, number)| json!({"number": number, "text": text});
        notes.filter(is_found).map(shown).collect()
    }
}

/// A memory as the page has it, with the stamp by which it is forgotten.
fn entry(memory: &Memory) -> Value {
    let mut entry = memory.entry();
    entry["recalled"] = memory.recalled.len().into();
    entry["stamp"] = memory.stamp().into();
    entry
}

/// The things a request names, each by its number, a later one in place of an earlier.
fn named<T>(
    listed: Option<&Value>,
    most: usize,
    read: impl Fn(&Value) -> Option<(i64, T)>,
) -> Option<Vec<(i64, T)>> {
    let listed = listed?
        .as_array()
        .filter(|listed| (1..=most).contains(&listed.len()))?;
    let mut named: Vec<(i64, T)> = Vec::new();
    for one in listed {
        let (number, it) = read(one)?;
        match named.iter_mut().find(|(known, _)| *known == number) {
            Some(known) => known.1 = it,
            None => named.push((number, it)),
        }
    }
    Some(named)
}

fn whole(one: &Value, name: &str) -> Option<i64> {
    one.get(name)?.as_i64().filter(|number| *number > 0)
}

fn stamped(one: &Value) -> Option<(i64, String)> {
    let stamp = one.get("stamp")?.as_str()?;
    let is_one = stamp.chars().count() == STAMP;
    is_one.then_some((whole(one, "id")?, stamp.to_owned()))
}

fn numbered(one: &Value) -> Option<(i64, String)> {
    let (longest, kept) = notes::limits();
    let text = one.get("text")?.as_str()?;
    let number = whole(one, "number").filter(|number| *number <= kept as i64)?;
    let is_one = (1..=longest).contains(&text.chars().count());
    is_one.then_some((number, text.to_owned()))
}

/// What became of the memories to forget, until all are gone or one could not be.
#[derive(Default)]
struct Forgotten {
    gone: Vec<i64>,
    changed: Vec<i64>,
    /// One was gone already, maybe by a request that got no answer.
    missing: bool,
}

impl Forgotten {
    fn go(&mut self, store: &Store<'_>, these: &[(i64, String)]) -> Result<(), Error> {
        for (id, stamp) in these {
            let read = Read {
                stamp: Some(stamp),
                ..Read::default()
            };
            match store.forget(*id, read) {
                Ok(_) => self.gone.push(*id),
                Err(Error::Missing(_)) => self.missing = true,
                Err(Error::Changed(_)) => self.changed.push(*id),
                Err(error) => return Err(error),
            }
        }
        Ok(())
    }
}

/// Something failed, whose code is `why`. What it said may name a file: the log hears its kind alone.
fn failed(asked: &Asked<'_>, user: &Identity, event: &'static str, why: &str) {
    Event::new(
        Level::Error,
        event,
        "An account's memories were not changed or read",
    )
    .request(asked.request)
    .code("account", &user.profile)
    .error(why)
    .outcome(Outcome::Failed)
    .write();
}

fn code(error: &Error) -> &'static str {
    match error {
        Error::File(_) => "file",
        Error::Stopped => "stopped",
        _ => "unexpected",
    }
}

/// Notes in the account's audit log what is gone, by number and never by its words.
fn note(asked: &Asked<'_>, user: &Identity, state: &Path, event: &str, numbers: (&str, Value)) {
    let log = AuditLog {
        state,
        rules: Rules::default(),
    };
    let mut entry = Map::from_iter([
        ("event".to_owned(), event.into()),
        ("source".to_owned(), "web".into()),
    ]);
    entry.insert(numbers.0.to_owned(), numbers.1);
    entry.insert("via".to_owned(), "web".into());
    entry.insert("request_id".to_owned(), asked.request.into());
    if let Err(error) = log.record(&entry.into()) {
        failed(
            asked,
            user,
            "web.audit.unwritten",
            &format!("{:?}", error.kind()),
        );
    }
}

impl Api {
    pub(super) fn memories(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let Some(listing) = Listing::read(&asked.call.query) else {
            return Ok(no(StatusCode::BAD_REQUEST, "listing"));
        };
        let unread = |why: &str| {
            failed(asked, user, "web.memories.unread", why);
            Ok(no(StatusCode::INTERNAL_SERVER_ERROR, "unread"))
        };
        let Ok(state) = inside::state_folder(&self.folder_of(user)) else {
            return unread("folder");
        };
        match listing.of(&state) {
            Ok(listed) => Ok(Said::json(StatusCode::OK, &listed)),
            Err(error) => unread(code(&error)),
        }
    }

    pub(super) fn forget_memories(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        self.access.did(&user.profile, CHANGED)?;
        let Some(these) = named(asked.body.get("memories"), AT_ONCE, stamped) else {
            return Ok(no(StatusCode::BAD_REQUEST, "choose"));
        };
        let kept = |why: &str| {
            failed(asked, user, "web.memories.kept", why);
            Ok(no(StatusCode::INTERNAL_SERVER_ERROR, "kept"))
        };
        let Ok(state) = inside::state_folder(&self.folder_of(user)) else {
            return kept("folder");
        };
        let store = Store::new(&state.join("memory.sqlite"));
        let mut done = Forgotten::default();
        let went = done.go(&store, &these);
        if !done.gone.is_empty() {
            // Also when a later one failed.
            let ids = ("ids", json!(done.gone));
            note(asked, user, &state, "memory_forgotten", ids);
        }
        if let Err(error) = went {
            return kept(code(&error));
        }
        // Not all of it is gone while a copy stays.
        if (!done.gone.is_empty() || done.missing) && store.drop_backup().is_err() {
            return kept("copy");
        }
        match store.count() {
            Ok(count) => Ok(Said::json(
                StatusCode::OK,
                &json!({"forgotten": done.gone, "changed": done.changed, "count": count}),
            )),
            Err(error) => kept(code(&error)),
        }
    }

    pub(super) fn forget_notes(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        self.access.did(&user.profile, CHANGED)?;
        let Some(these) = named(asked.body.get("notes"), notes::limits().1, numbered) else {
            return Ok(no(StatusCode::BAD_REQUEST, "choose_notes"));
        };
        let these: Vec<_> = these
            .into_iter()
            .filter_map(|(number, text)| Some((usize::try_from(number).ok()?, text)))
            .collect();
        let state = inside::state_folder(&self.folder_of(user));
        let done = state.and_then(|state| {
            let done = notes::forget_listed(&state.join("notes.json"), &these)?;
            Ok((state, done))
        });
        let (state, (gone, changed)) = match done {
            Ok(done) => done,
            Err(error) => {
                failed(
                    asked,
                    user,
                    "web.notes.kept",
                    &format!("{:?}", error.kind()),
                );
                return Ok(no(StatusCode::INTERNAL_SERVER_ERROR, "notes_kept"));
            }
        };
        if !gone.is_empty() {
            let numbers = ("numbers", json!(gone));
            note(asked, user, &state, "notes_forgotten", numbers);
        }
        let done = json!({"forgotten": gone, "changed": changed});
        Ok(Said::json(StatusCode::OK, &done))
    }
}
