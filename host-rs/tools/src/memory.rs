//! Long-term memory, asked for by Python: one call opens the file, does its work and closes it, so
//! nothing of a memory stays here after the answer (ADR 0084).
//!
//! What cannot be done is answered under `error`, as a kind that `jarvis_host/memoryprogram.py` turns
//! into Python's own exception. The log gets that kind and no other word.

use std::path::PathBuf;

use jarvis_memory::{Error, Memory, New, Read, Saved, Store};
use jarvis_system::until::Until;
use serde::Deserialize;
use serde_json::{Value, json};

pub const NAME: &str = "memory";

/// What is asked of the file at `path`.
#[derive(Deserialize)]
pub struct Asked {
    path: PathBuf,
    /// The language of replies, whose grammar words do not count.
    #[serde(default)]
    language: String,
    #[serde(flatten)]
    what: What,
}

#[derive(Deserialize)]
#[serde(tag = "do", rename_all = "snake_case")]
enum What {
    Count,
    Get {
        id: i64,
    },
    Newest {
        limit: usize,
        offset: usize,
    },
    Search {
        words: String,
        limit: usize,
        offset: usize,
    },
    Recall {
        words: String,
        outside: bool,
        /// When the request goes on without it.
        #[serde(default)]
        until: Until,
    },
    Unused {
        days: u64,
    },
    Save {
        text: String,
        topics: Option<Vec<String>>,
        outside: bool,
        separate: bool,
        replaces: Option<i64>,
        #[serde(flatten)]
        held: Held,
    },
    Forget {
        id: i64,
        #[serde(flatten)]
        held: Held,
    },
    Clear,
}

/// What Python read of the memory it wants changed.
#[derive(Deserialize)]
struct Held {
    revision: Option<i64>,
    stamp: Option<String>,
}

impl Held {
    fn read(&self) -> Read<'_> {
        Read {
            revision: self.revision,
            stamp: self.stamp.as_deref(),
        }
    }
}

/// Does what is asked. It waits for the disk, and for another program that has the file.
pub fn call(asked: &Asked) -> Value {
    let mut store = Store::new(&asked.path);
    store.language = &asked.language;
    if let What::Recall { until, .. } = asked.what {
        jarvis_tools_memory::in_time(&mut store, until);
    }
    done(&store, &asked.what).unwrap_or_else(|error| {
        let (kind, says) = match &error {
            Error::File(why) => ("file", why.as_str()),
            Error::Text(why) => ("text", why.as_str()),
            Error::Secret(why) => ("secret", *why),
            Error::Full => ("full", ""),
            Error::Missing(_) => ("missing", ""),
            Error::Changed(_) => ("changed", ""),
            // Only a recall is stopped, once the request went on without it.
            Error::Stopped => ("file", ""),
        };
        let mut said = json!({"error": kind, "says": says});
        if matches!(error, Error::Missing(_)) {
            // It may have gone without an answer, and still be in the copy.
            said["left"] = left(&store).into();
        }
        said
    })
}

fn done(store: &Store<'_>, what: &What) -> Result<Value, Error> {
    Ok(match what {
        What::Count => json!({"count": store.count()?}),
        What::Get { id } => json!({"memory": store.get(*id)?.as_ref().map(row)}),
        What::Newest { limit, offset } => rows(&store.newest(*limit, *offset)?),
        What::Search {
            words,
            limit,
            offset,
        } => rows(&store.search(words, *limit, *offset)?),
        What::Recall { words, outside, .. } => rows(&store.recall(words, *outside)?),
        What::Unused { days } => rows(&store.unused(*days)?),
        What::Save {
            text,
            topics,
            outside,
            separate,
            replaces,
            held,
        } => match store.save(New {
            text,
            topics: topics.as_deref(),
            outside: *outside,
            separate: *separate,
            replaces: replaces.map(|id| (id, held.read())),
        })? {
            Saved::New(memory) => json!({"status": "saved", "memory": row(&memory)}),
            Saved::Known(memory) => json!({"status": "known", "memory": row(&memory)}),
            Saved::Replaced(memory) => {
                json!({"status": "replaced", "memory": row(&memory), "left": left(store)})
            }
            Saved::Similar(close) => {
                let mut said = rows(&close);
                said["status"] = "similar".into();
                said
            }
        },
        What::Forget { id, held } => {
            let gone = store.forget(*id, held.read())?;
            json!({"memory": row(&gone), "left": left(store)})
        }
        What::Clear => {
            let count = store.clear()?;
            json!({"count": count, "left": left(store)})
        }
    })
}

/// Why a copy that holds what is gone could not be deleted, empty when it could.
fn left(store: &Store<'_>) -> String {
    store.drop_backup().err().unwrap_or_default()
}

fn rows(memories: &[Memory]) -> Value {
    json!({"memories": memories.iter().map(row).collect::<Vec<_>>()})
}

/// The fields in the order of Python's `Memory`.
fn row(memory: &Memory) -> Value {
    json!([
        memory.id,
        memory.text,
        memory.topics,
        memory.saved,
        memory.changed,
        memory.outside,
        memory.recalled,
        memory.revision,
    ])
}
