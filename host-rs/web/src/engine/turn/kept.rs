//! Where a request is recorded, as the Python agent records it in the profile: its transcript and the
//! audit log. A record that cannot be written ends no request.

use std::{
    io,
    sync::{
        Arc,
        atomic::{AtomicUsize, Ordering},
    },
    time::Duration,
};

use jarvis_contracts::Json;
use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_program::log::{Event, Level};
use jarvis_secrets::is_plain_name;
use serde_json::{Map, Value, json};
use tokio::task::spawn_blocking;

use super::{
    super::transcript::{self, Shown, Transcript},
    TurnAsked,
    actions::Actions,
    reads::UNCHECKED,
};
use crate::store::inside::Inside;

type Object = Map<String, Value>;

/// Whose words a request is.
const OWN: &str = "owner_speech";
/// How much of a call's name is kept.
const LONGEST_KEY: usize = 80;
/// What marks an event as the word of the engine.
const ENGINE: &str = "engine";
const NO_NAME: &str = jarvis_contracts::AUDIT.at("no_name").words();
/// The most of a text that is kept of the engine's own events.
pub const LONGEST: usize = Json::new(include_str!("../../../../../contracts/gate.json"))
    .at("compared")
    .at("audited")
    .whole();
/// Bytes of the audit log, one of the files it keeps, for what the engine of a request can bring about as
/// often as it likes: its own decisions, and the refusals of what it asks for.
const MOST_DECIDED: usize = jarvis_contracts::AUDIT.at("log_bytes").whole();
/// Bytes of the results of one request in its transcript.
const MOST_RESULTS: usize = 128 * 1024 * 1024;
/// The engine's own decisions, with the fields that are kept of each. Everything else in the log is
/// written by this server, about what it did itself: no engine may write that.
const DECISIONS: [(&str, &[&str]); 10] = [
    ("answer_replaced", &[]),
    ("answer_sent_back", &["why"]),
    ("answer_went_on", &["part"]),
    ("lookups_capped", &["lookups"]),
    ("narration_dropped", &["op", "reason"]),
    ("no_progress", &["calls", "made"]),
    ("quiet_overruled", &[]),
    ("reply_trimmed", &[]),
    ("steer_refused", &["origin"]),
    (
        "tool_outcome",
        &[
            "version",
            "attempt",
            "op",
            "environment",
            "phase",
            "source",
            "outcome",
            "reason",
            "mode",
            "changes",
            "incomplete",
            "started",
            "exit_code",
            "certain",
            "elapsed_ms",
            "truncated",
        ],
    ),
];

/// It is written on threads of its own, for another program may have a file locked for a while.
#[derive(Clone)]
pub struct Kept(Arc<Records>);

struct Records {
    /// The folder with the audit log, held open: what stands in its place later gets no record.
    state: Inside,
    rules: Rules,
    /// None: the session has no name to keep one by.
    transcript: Option<Transcript>,
    /// The name of the request in the log.
    request: String,
    /// The bytes that count for `MOST_DECIDED`.
    decided: AtomicUsize,
    /// The bytes of the results in the transcript.
    results: AtomicUsize,
}

/// The fields to keep of an `audit` event of the engine, or None if it is not its own to say. A list
/// or an object in one is left out.
fn decision(event: &Object) -> Option<Object> {
    let name = event.get("event")?.as_str()?;
    let (_, fields) = DECISIONS.iter().find(|(known, _)| *known == name)?;
    let kept = fields.iter().filter_map(|field| {
        let value = match event.get(*field)? {
            Value::String(text) => text.chars().take(LONGEST).collect::<String>().into(),
            value @ (Value::Number(_) | Value::Bool(_)) => value.clone(),
            _ => return None,
        };
        Some(((*field).to_owned(), value))
    });
    let named = [("event".to_owned(), name.into())];
    Some(named.into_iter().chain(kept).collect())
}

impl Records {
    /// Writes an event that the engine can bring about, while there is room for those.
    fn note_theirs(&self, event: Object) {
        let size = serde_json::to_string(&event).map_or(0, |event| event.len());
        let before = self.decided.fetch_add(size, Ordering::Relaxed);
        if before + size <= MOST_DECIDED {
            self.note(event);
        } else if before <= MOST_DECIDED {
            let words = "The engine of a request decided more than the audit log keeps of one";
            Event::new(Level::Warning, "web.audit.overrun", words).write();
        }
    }

    /// Writes one event with its fields, and through where it came.
    fn note(&self, mut event: Object) {
        event.insert("via".to_owned(), "web".into());
        if !self.request.is_empty() {
            event.insert("request_id".to_owned(), self.request.as_str().into());
        }
        if let Some(op) = event.get_mut("op")
            && !op
                .as_str()
                .is_none_or(|op| op.is_empty() || is_plain_name(op))
        {
            *op = NO_NAME.into(); // The model made it up, and may have hidden an address in it.
        }
        let written = self.state.place().and_then(|state| {
            let log = AuditLog {
                state: &state,
                rules: self.rules,
            };
            log.record(&event.into())
        });
        if let Err(error) = written {
            let words = "The audit log of a request was not written";
            Event::new(Level::Error, "web.audit.unwritten", words)
                .error(format_args!("{:?}", error.kind()))
                .write();
        }
    }

    fn write(&self, what: impl FnOnce(&Transcript) -> anyhow::Result<()>) {
        let Some(transcript) = &self.transcript else {
            return;
        };
        if let Err(error) = what(transcript) {
            let kind = error.downcast_ref().map(io::Error::kind);
            let words = "The transcript of a request was not written";
            let kind = kind.unwrap_or(io::ErrorKind::Other);
            Event::new(Level::Error, "web.transcript.unwritten", words)
                .error(format_args!("{kind:?}"))
                .write();
        }
    }
}

impl Kept {
    /// With the open folder for what is left to do. An error when a folder of the records cannot be made
    /// or is a link.
    pub async fn of(asked: &TurnAsked, privacy: &Value) -> io::Result<(Self, Arc<Inside>)> {
        let rules = Rules {
            keep_days: privacy["keep_days"]
                .as_u64()
                .and_then(|days| u32::try_from(days).ok())
                .unwrap_or_default(),
            digest: privacy["audit_text"] == "digest",
        };
        let (profile, session) = (asked.profile.clone(), asked.session.clone());
        let request = asked.logged.clone();
        let made = spawn_blocking(move || {
            let state = Inside::root(&profile)?.folder("state")?.folder("jarvis")?;
            let checks = state.folder("checks")?.into();
            transcript::folder(&profile)?.folder("pictures")?;
            let kept = Self(Arc::new(Records {
                state,
                rules,
                transcript: Transcript::of(&profile, &session).ok(),
                request,
                decided: AtomicUsize::default(),
                results: AtomicUsize::default(),
            }));
            Ok((kept, checks))
        });
        made.await?
    }

    async fn on(&self, work: impl FnOnce(&Records) + Send + 'static) {
        let records = self.0.clone();
        // It only fails when the server ends.
        let _ = spawn_blocking(move || work(&records)).await;
    }

    /// Keeps a decision of the engine's own, marked as its word. No other event is one.
    pub async fn decided(&self, event: &Object) {
        let Some(mut kept) = decision(event) else {
            return;
        };
        kept.insert("by".to_owned(), ENGINE.into());
        self.on(move |records| records.note_theirs(kept)).await;
    }

    pub async fn asked(&self, asked: &TurnAsked) {
        let (words, pictures) = (asked.words.clone(), asked.pictures.clone());
        self.on(move |records| {
            let mut event = object(json!({"event": "request", "text": words, "origin": OWN}));
            if !pictures.is_empty() {
                let names = pictures.iter().map(|picture| &*picture.name);
                event.insert("pictures".to_owned(), names.collect::<Vec<_>>().into());
            }
            records.note(event);
            records.write(|transcript| transcript.request(&words, &pictures));
        })
        .await;
    }

    /// Keeps words that were added while the request ran.
    pub async fn added(&self, words: &str) {
        let words = words.to_owned();
        self.on(move |records| {
            records.note(object(
                json!({"event": "steered", "text": words, "origin": OWN}),
            ));
            records.write(|transcript| transcript.added(&words));
        })
        .await;
    }

    /// Keeps an answer of the model, the `count`th of the request.
    pub async fn answered(&self, answer: Value, count: u64, took: Duration) {
        let mut event = json!({
            "event": "model_call",
            "step": count - 1,
            "seconds": hundredths(took),
        });
        for name in ["prompt_tokens", "completion_tokens"] {
            if let Some(tokens) = answer["usage"].get(name) {
                event[name] = tokens.clone();
            }
        }
        self.on(move |records| {
            records.note(object(event));
            records.write(|transcript| transcript.answer(&answer, count, took));
        })
        .await;
    }

    pub async fn replied(&self, reply: &str, took: Duration) {
        let reply = reply.to_owned();
        let event = json!({"event": "reply", "text": reply, "seconds": hundredths(took)});
        self.on(move |records| {
            records.note(object(event));
            records.write(|transcript| transcript.reply(&reply, took));
        })
        .await;
    }

    /// Keeps that a call began. `is_made_up`: no tool has that name, so the log says whose word it is.
    pub async fn called(&self, op: &str, args: Object, is_made_up: bool) {
        let mut event = object(json!({"event": "tool_call", "op": op, "args": args}));
        if is_made_up {
            event.insert("by".to_owned(), ENGINE.into());
        }
        self.on(move |records| records.note(event)).await;
    }

    /// Keeps of a call that began that nobody knows what it did.
    pub async fn lost(&self, op: &str, key: &str) {
        let action: String = key.chars().take(LONGEST_KEY).collect();
        let event = json!({
            "event": "tool_outcome",
            "op": op,
            "action": action,
            "outcome": "uncertain",
        });
        self.on(move |records| records.note(object(event))).await;
    }

    /// Keeps a line about a call that this server did itself.
    pub async fn noted(&self, op: &str, line: Value) {
        let mut event = object(line);
        event.insert("op".to_owned(), op.into());
        self.on(move |records| records.note(event)).await;
    }

    /// Takes a place for an action, or says why there is none.
    pub async fn takes(&self, actions: &Arc<Actions>, op: &str) -> Option<String> {
        let (records, actions) = (self.0.clone(), actions.clone());
        let mut event = object(json!({"event": "action_limit", "op": op}));
        let taken = spawn_blocking(move || {
            if actions.take(&records.state) {
                return None;
            }
            event.extend(actions.limits());
            records.note_theirs(event);
            Some(actions.refusal().text)
        });
        taken.await.unwrap_or_else(|_| Some(UNCHECKED.to_owned()))
    }

    /// Keeps that a tool was refused, as the request has looked up enough.
    pub async fn capped(&self, name: &str, lookups: u64) {
        let op: String = name.chars().take(LONGEST_KEY).collect();
        let event = object(json!({"event": "lookups_capped", "op": op, "lookups": lookups}));
        self.on(move |records| records.note_theirs(event)).await;
    }

    /// Keeps that the request gets what a thorough look needs.
    pub async fn deepened(&self, lookups: u64, more_s: &Value) {
        let event = json!({
            "event": "research_deepened",
            "lookups": lookups,
            "more_seconds": more_s,
        });
        self.on(move |records| records.note(object(event))).await;
    }

    /// Keeps what a tool gave back, and from where that came.
    pub async fn result(&self, key: &str, name: &str, text: &str, ok: bool, origin: &str) {
        let before = self.0.results.fetch_add(text.len(), Ordering::Relaxed);
        let has_room = before + text.len() <= MOST_RESULTS;
        let text = if has_room { text } else { transcript::CUT };
        let [key, name, text, origin] = [key, name, text, origin].map(str::to_owned);
        self.on(move |records| {
            let result = Shown {
                name: &name,
                text: &text,
                ok,
                origin: &origin,
            };
            records.write(|transcript| transcript.result(&key, &result));
        })
        .await;
    }

    /// Notes which memories stand beside the words.
    pub async fn recalled(&self, ids: &Value) {
        let event = object(json!({"event": "memory_recall", "ids": ids}));
        self.on(move |records| records.note(event)).await;
    }
}

fn object(value: Value) -> Object {
    match value {
        Value::Object(fields) => fields,
        _ => Object::new(),
    }
}

fn hundredths(took: Duration) -> f64 {
    (took.as_secs_f64() * 100.0).round_ties_even() / 100.0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_engine_can_write_nothing_but_its_own_decisions() {
        let kept = |event: Value| decision(&object(event)).map(Value::from);
        for other in ["request", "reply", "confirmation", "", "model_call"] {
            assert_eq!(kept(json!({"event": other, "text": "x"})), None, "{other}");
        }
        assert_eq!(kept(json!({"event": ["reply"]})), None);
        let event = json!({"event": "no_progress", "calls": 3, "made": [1], "origin": "owner"});
        assert_eq!(
            kept(event),
            Some(json!({"event": "no_progress", "calls": 3}))
        );
        let long = json!({"event": "answer_sent_back", "why": "é".repeat(LONGEST + 9)});
        assert_eq!(kept(long).unwrap()["why"], "é".repeat(LONGEST));
    }

    #[tokio::test]
    async fn an_engine_fills_only_a_part_of_the_log() {
        let folder = jarvis_system::folder::Private::new(&std::env::temp_dir(), "jarvis-web-");
        let folder = folder.unwrap();
        let kept = Kept(Arc::new(Records {
            state: Inside::root(folder.path()).unwrap(),
            rules: Rules {
                keep_days: 9,
                digest: false,
            },
            transcript: None,
            request: String::new(),
            decided: AtomicUsize::new(MOST_DECIDED - 1000),
            results: AtomicUsize::default(),
        }));
        let event = object(json!({"event": "answer_sent_back", "why": "x".repeat(300)}));
        for _ in 0..20 {
            kept.decided(&event).await;
        }
        // Refusals that an engine brings about by asking again and again, too.
        let actions = Arc::new(Actions::of(
            &json!({"max_actions": 0, "actions_window_s": 60}),
        ));
        for _ in 0..20 {
            kept.capped("run_command", 5).await;
            assert!(kept.takes(&actions, "run_command").await.is_some());
        }
        kept.lost("run_command", "c1").await;
        let log = std::fs::read_to_string(folder.path().join("audit.jsonl")).unwrap();
        let rows: Vec<_> = log.lines().collect();
        assert!((2..9).contains(&rows.len()), "{}", rows.len());
        assert!(
            rows.last().unwrap().contains("uncertain"),
            "this server's own words stay"
        );
    }

    #[tokio::test]
    async fn the_results_of_a_request_fill_only_so_much_of_its_transcript() {
        let folder = jarvis_system::folder::Private::new(&std::env::temp_dir(), "jarvis-web-");
        let folder = folder.unwrap();
        let session = "20261222-101500-aaaaaa";
        let kept = Kept(Arc::new(Records {
            state: Inside::root(folder.path()).unwrap(),
            rules: Rules::default(),
            transcript: Transcript::of(folder.path(), session).ok(),
            request: String::new(),
            decided: AtomicUsize::default(),
            results: AtomicUsize::new(MOST_RESULTS - 10),
        }));
        for (key, text) in [("c1", "high tide"), ("c2", "low tide")] {
            kept.result(key, "read_file", text, true, "file").await;
        }
        let file = transcript::folder(folder.path()).unwrap().place().unwrap();
        let rows = std::fs::read_to_string(file.join(format!("{session}.jsonl"))).unwrap();
        assert!(rows.contains("high tide") && !rows.contains("low tide"));
        assert!(rows.contains(transcript::CUT) && rows.contains("c2"));
    }
}
