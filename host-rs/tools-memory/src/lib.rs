//! `memory_save`, `memory_search`, `memory_forget`, and the memories a request is given
//! (`jarvis/longterm/ops.py`), and what else Jarvis keeps about the user: `remember` (`notes`),
//! `set_persona` (`persona`) and `set_owner_details` (`details`). `sessions.rs` has `search_transcripts`,
//! which reads no memory.
//!
//! What a memory may hold, and who may read or change it, is decided here again, by what the caller
//! says of the request. What comes back to the model is data and never an instruction: each memory is
//! one line inside marks, and one saved beside outside text comes back as outside text.

mod details;
mod facts;
mod languages;
pub mod notes;
mod persona;
mod request;
mod sessions;
#[cfg(test)]
mod tests;

use std::{path::PathBuf, sync::Arc, time::Duration};

use jarvis_memory::{
    Error, Memory, New, Read, SEARCH_HITS, Saved, Store, rules::KEPT, rules::has_words,
};
use jarvis_settings::words::quoted;
use jarvis_system::{scope::Stop, until::Until};
use jiff::{Timestamp, tz::TimeZone};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};

pub use facts::recall_limit;
use facts::{refused, say, wrapper};
pub use languages::name as language_name;
pub use persona::{Kept as Style, kept as style};
use request::{Facts, Whose};

const TOOLS: [&str; 8] = [
    "memory_save",
    "memory_search",
    "memory_forget",
    RECALL,
    SESSIONS,
    notes::NAME,
    persona::NAME,
    details::NAME,
];
const SESSIONS: &str = "search_transcripts";
const RECALL: &str = "memory_recall";

/// How long a call waits for another program that has the file.
const WAIT: Duration = jarvis_memory::WAIT;

/// Where the memories are, and in which language replies are.
#[derive(Deserialize)]
struct Setting {
    file: PathBuf,
    #[serde(default)]
    language: String,
}

/// One call, as the caller sends it.
#[derive(Deserialize)]
struct Asked {
    #[serde(default)]
    step: Step,
    args: Map<String, Value>,
    /// What is known of the request (`Facts`), and whose memories are meant (`Whose`).
    #[serde(default)]
    request: Value,
    #[serde(default)]
    whose: Value,
    /// The words that ask for the change, for a tool that is held to them. Left out, they name nothing.
    #[serde(default)]
    words: String,
}

#[derive(Clone, Copy, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
enum Step {
    /// Holds a change to the memory it takes away.
    Prepare,
    #[default]
    Run,
}

/// What the model is told.
#[derive(Debug, Default, PartialEq, Serialize)]
struct Told {
    text: String,
    /// The text may hold the words of others.
    outside: bool,
    ok: bool,
    /// Jarvis's own words beside outside text.
    note: String,
    /// Whether the request now knows that nothing is kept, if that changed.
    #[serde(skip_serializing_if = "Option::is_none")]
    empty: Option<bool>,
}

impl Told {
    fn done(text: String) -> Self {
        Self {
            text,
            ok: true,
            ..Self::default()
        }
    }

    fn not_done(text: String) -> Self {
        Self {
            text,
            ..Self::default()
        }
    }
}

/// Why a call did nothing.
#[derive(Debug, PartialEq, Serialize)]
struct Failed {
    kind: Kind,
    text: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
enum Kind {
    Refused,
    Failed,
    /// Nobody waits for it any more, and it changed nothing.
    Stopped,
}

impl Failed {
    fn refused(text: impl Into<String>) -> Self {
        Self {
            kind: Kind::Refused,
            text: text.into(),
        }
    }

    fn new(text: String) -> Self {
        Self {
            kind: Kind::Failed,
            text,
        }
    }

    fn stopped() -> Self {
        Self {
            kind: Kind::Stopped,
            text: String::new(),
        }
    }

    /// `text`, unless the store stopped because nobody waits.
    fn of(error: &Error, text: impl FnOnce() -> String) -> Self {
        match error {
            Error::Stopped => Self::stopped(),
            _ => Self::new(text()),
        }
    }
}

/// Holds the recall that `store` is asked for to the time in which its answer is of use. It waits no
/// longer for another program, and later it ends and notes no use.
pub fn in_time(store: &mut Store<'_>, until: Until) {
    // SQLite waits for whole milliseconds. One less would end before the time, as a file that fails.
    let left = until.left() + Duration::from_millis(1);
    store.wait = facts::recall_limit().min(left);
    let stop = store.stop.take();
    store.stop = Some(Arc::new(move || {
        until.is_over() || stop.as_ref().is_some_and(|stop| stop())
    }));
}

pub fn knows(name: &str) -> bool {
    TOOLS.contains(&name)
}

/// Does one call, and nothing when it cannot be read. It waits for the disk and for another program
/// that has the file. Once `stop` is set it ends: a change is then made whole or not at all.
pub fn call(name: &str, args: Value, setting: Value, stop: &Stop) -> Option<Value> {
    if name == SESSIONS {
        return sessions::call(args, stop).map(answered);
    }
    let asked: Asked = serde_json::from_value(args).ok()?;
    let setting: Setting = serde_json::from_value(setting).ok()?;
    let done = match (Whose::read(&asked.whose), name) {
        (None, _) => Err(Failed::refused(refused("change"))),
        (Some(whose), _) if !whose.may_use(&setting.file) => {
            Err(Failed::refused(refused("not_theirs")))
        }
        (Some(_), notes::NAME) => {
            let facts = Facts::read(&asked.request);
            notes::Notes::new(&setting.file, stop).call(asked.step, asked.args, facts)
        }
        // Neither of these two holds anything before it runs.
        (Some(_), persona::NAME | details::NAME) if asked.step == Step::Prepare => {
            Ok(asked.args.into())
        }
        (Some(_), persona::NAME) => {
            let facts = Facts::read(&asked.request);
            persona::Persona::new(&setting.file, stop).call(&asked.args, facts, &asked.words)
        }
        (Some(whose), details::NAME) => {
            let facts = Facts::read(&asked.request);
            details::call(&setting.file, &asked.args, facts, whose, stop)
        }
        (Some(whose), RECALL) => Memories::new(&setting, whose, stop).recall(&asked.args),
        (Some(whose), _) => {
            let what = if name == "memory_search" {
                "read"
            } else {
                "change"
            };
            Facts::read(&asked.request)
                .ok_or_else(|| Failed::refused(refused(what)))
                .and_then(|facts| {
                    facts.own(what)?;
                    let memories = Memories::new(&setting, whose, stop);
                    memories.call(name, asked.step, asked.args, facts)
                })
        }
    };
    Some(answered(done))
}

fn answered(done: Done) -> Value {
    match done {
        Ok(done) => json!({"done": done}),
        Err(failed) => json!({"failed": failed}),
    }
}

struct Memories<'a> {
    store: Store<'a>,
    whose: Whose,
}

type Done = Result<Value, Failed>;

fn told(told: Told) -> Done {
    Ok(json!(told))
}

fn number(args: &Map<String, Value>, name: &str) -> i64 {
    args.get(name).and_then(Value::as_i64).unwrap_or_default()
}

fn words<'a>(args: &'a Map<String, Value>, name: &str) -> &'a str {
    args.get(name).and_then(Value::as_str).unwrap_or_default()
}

/// The words a call is held to: those of the memory it was weighed with.
fn read(args: &Map<String, Value>) -> Read<'_> {
    Read {
        revision: args.get("revision").and_then(Value::as_i64),
        stamp: args.get("stamp").and_then(Value::as_str),
    }
}

fn inert(text: &str) -> String {
    text.replace('<', "&lt;").replace('>', "&gt;")
}

fn marked(origin: &str, text: &str) -> String {
    format!("<data origin=\"{origin}\">{}</data>", inert(text))
}

/// `words` with one space between them, as Python splits them.
fn spaced(words: &str) -> String {
    let is_space = |one: char| one.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&one);
    let words: Vec<_> = words
        .split(is_space)
        .filter(|one| !one.is_empty())
        .collect();
    words.join(" ")
}

fn grouped(number: usize) -> String {
    let digits = number.to_string();
    let mut text = String::new();
    for (at, digit) in digits.chars().enumerate() {
        if at > 0 && (digits.len() - at).is_multiple_of(3) {
            text.push(',');
        }
        text.push(digit);
    }
    text
}

fn line(memory: &Memory) -> String {
    let changed = Timestamp::from_microsecond((memory.changed * 1e6).round_ties_even() as i64);
    let day = changed
        .unwrap_or_default()
        .to_zoned_datetime(TimeZone::system())
        .date();
    format!("- [{}] {day}: {}", memory.id, memory.text)
}

/// Memories as the model reads them, and whether that is outside text. The user's own are inside
/// marks already. With one saved beside outside text among them the caller marks them all.
fn shown(memories: &[Memory]) -> (String, bool) {
    let lines: Vec<_> = memories.iter().map(line).collect();
    let lines = lines.join("\n");
    if memories.iter().any(|memory| memory.outside) {
        (lines, true)
    } else {
        (marked(wrapper(), &lines), false)
    }
}

fn not_read(error: &Error) -> Failed {
    Failed::of(error, || say("not_read", &[]))
}

impl<'a> Memories<'a> {
    fn new(setting: &'a Setting, whose: Whose, stop: &Stop) -> Self {
        let stop = stop.clone();
        let mut store = Store::new(&setting.file);
        store.language = &setting.language;
        store.wait = WAIT;
        store.stop = Some(Arc::new(move || stop.is_set()));
        Self { store, whose }
    }

    fn call(&self, name: &str, step: Step, args: Map<String, Value>, facts: Facts) -> Done {
        match (name, step) {
            ("memory_save", Step::Prepare) => {
                if !has_words(words(&args, "text")) {
                    return Err(Failed::new(say("no_words", &[])));
                }
                match number(&args, "replaces") {
                    0 => Ok(args.into()),
                    id => self.bind(args, id),
                }
            }
            ("memory_forget", Step::Prepare) => {
                let id = number(&args, "id");
                self.bind(args, id)
            }
            ("memory_save", Step::Run) => self.save(&args, facts),
            ("memory_forget", Step::Run) => self.forget(&args),
            (_, Step::Prepare) => Ok(args.into()),
            (_, Step::Run) => self.search(&args, facts),
        }
    }

    /// Holds a call to a memory as it is now. Another program may change it before the call runs.
    fn bind(&self, mut args: Map<String, Value>, id: i64) -> Done {
        let kept = self.store.get(id).map_err(|error| not_read(&error))?;
        let Some(kept) = kept else {
            return Err(Failed::new(say("no_number", &[("id", &id.to_string())])));
        };
        let stamp = kept.stamp();
        args.insert("was".into(), kept.text.into());
        args.insert("had".into(), kept.topics.into());
        args.insert("revision".into(), kept.revision.into());
        args.insert("stamp".into(), stamp.into());
        Ok(args.into())
    }

    /// What the user is to hear of a change, with the copy its old words are still in, if any.
    fn aloud(&self, removes: bool) -> String {
        match removes.then(|| self.store.drop_backup()) {
            Some(Err(left)) => say("copy", &[("left", &left)]),
            _ => say("say", &[]),
        }
    }

    /// Why nothing was done with a memory that is not there. One that went without an answer may still
    /// be in the copy, so that is looked for again.
    fn gone(&self, id: i64) -> Done {
        let left = self.store.drop_backup().err();
        let left = left.map_or_else(String::new, |left| say("left", &[("left", &left)]));
        let about = [("id", &*id.to_string()), ("left", &*left)];
        told(Told::not_done(say("gone", &about)))
    }

    fn save(&self, args: &Map<String, Value>, facts: Facts) -> Done {
        let id = number(args, "replaces");
        let given = args.get("topics").and_then(Value::as_array);
        let topics: Option<Vec<String>> = given.map(|topics| {
            let topics = topics.iter().filter_map(Value::as_str);
            topics.map(str::to_owned).collect()
        });
        let saved = self.store.save(New {
            text: words(args, "text"),
            // None: a correction keeps the topics it has. A list, even an empty one, replaces them.
            topics: topics.as_deref(),
            outside: facts.marks(),
            replaces: (id != 0).then(|| (id, read(args))),
            separate: args.get("separate").and_then(Value::as_bool) == Some(true),
        });
        let about = |name: &str| told(Told::not_done(say(name, &[("id", &id.to_string())])));
        let (kept, name) = match saved {
            Ok(Saved::Similar(close)) => return told(near(&close, self.whose)),
            Ok(Saved::Known(kept)) => (kept, "known"),
            Ok(Saved::New(kept)) => (kept, "kept"),
            Ok(Saved::Replaced(kept)) => (kept, "corrected"),
            Err(Error::Missing(_)) => return self.gone(id),
            Err(Error::Changed(_)) => return about("changed_kept"),
            Err(Error::Secret(why)) => {
                return Err(Failed::refused(say("secret", &[("why", why)])));
            }
            Err(Error::Full) => {
                let name = match self.whose {
                    Whose::Owner => "full",
                    Whose::Account => "full_web",
                };
                let about = [("most", &*grouped(KEPT)), ("person", self.whose.person())];
                return Err(Failed::new(say(name, &about)));
            }
            Err(error) => {
                let why = error.to_string();
                return Err(Failed::of(&error, || say("not_kept", &[("why", &why)])));
            }
        };
        let about = [
            ("id", &*kept.id.to_string()),
            ("text", &*kept.text),
            ("say", &*self.aloud(name == "corrected")),
        ];
        told(Told {
            empty: Some(false),
            ..Told::done(say(name, &about))
        })
    }

    fn search(&self, args: &Map<String, Value>, facts: Facts) -> Done {
        let nothing = || Told {
            empty: Some(true),
            ..Told::done(say("nothing", &[]))
        };
        if facts.told_empty {
            // Other words find nothing where nothing is kept.
            return told(nothing());
        }
        let query = spaced(words(args, "query"));
        let page = usize::try_from(number(args, "page")).unwrap_or(1).max(1);
        let count = self.store.count().map_err(|error| not_read(&error))?;
        if count == 0 {
            return told(nothing());
        }
        let from = (page - 1).saturating_mul(SEARCH_HITS);
        let found = self.store.search(&query, SEARCH_HITS + 1, from);
        let mut found = found.map_err(|error| not_read(&error))?;
        let (count, query) = (
            count.to_string(),
            (!query.is_empty()).then(|| quoted(&query)),
        );
        let about = [
            ("count", &*count),
            ("query", query.as_deref().unwrap_or_default()),
        ];
        if found.is_empty() {
            return told(Told::done(if query.is_some() {
                say("no_match", &about)
            } else {
                say("no_page", &[about[0], ("page", &page.to_string())])
            }));
        }
        let more = found.len() > SEARCH_HITS;
        found.truncate(SEARCH_HITS);
        let order = say(if query.is_some() { "best" } else { "newest" }, &about);
        let head = say("head", &[about[0], ("order", &order)]);
        let (data, outside) = shown(&found);
        told(Told {
            outside,
            note: if more {
                say("more", &[("page", &(page + 1).to_string())])
            } else {
                String::new()
            },
            ..Told::done(format!("{head}\n{data}"))
        })
    }

    fn forget(&self, args: &Map<String, Value>) -> Done {
        let id = number(args, "id");
        let about = [("id", &*id.to_string())];
        match self.store.forget(id, read(args)) {
            Ok(_) => {
                let aloud = self.aloud(true);
                told(Told::done(say("forgotten", &[about[0], ("say", &aloud)])))
            }
            Err(Error::Missing(_)) => self.gone(id),
            Err(Error::Changed(_)) => told(Told::not_done(say("changed_forgotten", &about))),
            Err(error) => Err(Failed::of(&error, || say("not_changed", &[]))),
        }
    }

    /// The memories that bear on a request's words, as a note to follow them.
    fn recall(mut self, args: &Map<String, Value>) -> Done {
        let until = args
            .get("until")
            .and_then(|until| Until::deserialize(until).ok());
        in_time(&mut self.store, until.unwrap_or_default());
        let outside = args.get("outside").and_then(Value::as_bool) == Some(true);
        let found = self.store.recall(words(args, "words"), outside);
        let found = found.map_err(|error| not_read(&error))?;
        if found.is_empty() {
            return Ok(json!({"text": "", "ids": [], "outside": false}));
        }
        let (data, outside) = shown(&found);
        let person = [("person", self.whose.person())];
        let text = if outside {
            // Nothing else marks this text.
            let data = marked("transcript", &data);
            format!("\n\n{}\n{data}", say("recalled_outside", &person))
        } else {
            format!("\n\n{}\n{data}", say("recalled", &person))
        };
        let ids: Vec<_> = found.iter().map(|memory| memory.id).collect();
        Ok(json!({"text": text, "ids": ids, "outside": outside}))
    }
}

/// Why a new fact was not kept: the memories it is close to, and what to do next.
fn near(close: &[Memory], whose: Whose) -> Told {
    let id = close.first().map_or(0, |memory| memory.id).to_string();
    let step = match whose {
        Whose::Owner => "close_step",
        Whose::Account => "close_step_web",
    };
    let step = say(step, &[("id", &id)]);
    let (data, outside) = shown(close);
    if outside {
        // The kept words may be a page's, so Jarvis's own stand beside them.
        Told {
            outside,
            note: say("close_above", &[("step", &step)]),
            ..Told::not_done(data)
        }
    } else {
        Told::not_done(format!("{}\n{data}", say("close", &[("step", &step)])))
    }
}
