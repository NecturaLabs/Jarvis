//! What a request may change.
//!
//! The gate decides (`jarvis_gate::web`). Edits and commands in the user's folder need no question. What
//! others see of the user's sites does: this asks the model for it, about the user's own words and nothing
//! else, and keeps for the next request of the chat what this one leaves to do.

use std::{
    fs,
    io::{Read as _, Write as _},
    path::PathBuf,
    sync::{
        Arc, Mutex, PoisonError,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

use jarvis_gate::web::{
    self,
    allow::Work,
    check::{Check, Message, Now, Reply, Step, digest},
};
use jarvis_program::log::{Event, Level};
use rustix::fs::{Mode, OFlags};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use tokio::{sync::watch, task::spawn_blocking};

use super::super::{
    calls::Calls,
    model::{Failed, Question},
};
use crate::store::{hex, inside::Inside, random};

type Object = Map<String, Value>;

const VERSION: u8 = 2;
const MOST_BYTES: usize = 65_536;
pub const STOPPED: &str =
    jarvis_contracts::Json::new(include_str!("../../../../../contracts/gate.json"))
        .at("web")
        .at("refused")
        .at("cancelled")
        .words();

/// What is kept of a request for the next one of its chat, in the form that Python wrote it.
/// Most of it is of requests that Python's agent answered.
#[derive(Debug, Deserialize, Serialize)]
struct Record {
    #[serde(default = "version")]
    version: u8,
    run: String,
    task: String,
    #[serde(default)]
    unfinished_goal: String,
    #[serde(default)]
    pending: String,
    #[serde(default)]
    unresolved: bool,
    #[serde(default)]
    effects: Vec<Value>,
    #[serde(default)]
    checks: Vec<Value>,
    #[serde(default)]
    intent: Object,
    #[serde(default)]
    sequence: i64,
    #[serde(default)]
    revision: String,
    #[serde(default)]
    builds: Vec<Value>,
    #[serde(default)]
    stale_builds: Vec<Value>,
    #[serde(default)]
    write_refused: bool,
    #[serde(default)]
    refused_targets: Vec<Value>,
    #[serde(default)]
    prior_project: String,
    #[serde(default)]
    prior_project_file: bool,
    #[serde(default)]
    reviews: Object,
}

fn version() -> u8 {
    VERSION
}

/// The user's words of the request, with those that were added.
#[derive(Default)]
struct Words {
    all: String,
    /// Words came that no check has seen.
    is_new: bool,
}

#[derive(Default)]
struct State {
    /// Begun with the first question.
    check: Option<Check>,
}

/// What a request needs for it.
pub struct Given {
    pub calls: Arc<Calls>,
    /// The longest the model may take over an answer.
    pub model_s: f64,
    pub workspace: PathBuf,
    /// The folder of the records, held open.
    pub records: Arc<Inside>,
    /// The name of the chat's record, if it can have one.
    pub session: Option<String>,
    pub run: String,
    pub history: Vec<Message>,
    /// The user's words, and those that were added before a restart.
    pub words: Vec<String>,
    pub stop: watch::Receiver<bool>,
}

/// One request's limits. The questions are answered one after the other.
pub struct Allowed {
    given: Given,
    clock: Instant,
    words: Mutex<Words>,
    is_over: AtomicBool,
    /// An edit or a command had its yes.
    has_worked: AtomicBool,
    state: tokio::sync::Mutex<State>,
}

fn read(records: &Inside, session: &str) -> Option<Record> {
    let file = records.file(&format!("{session}.json"), OFlags::RDONLY);
    let mut text = Vec::new();
    file.ok()?
        .take(MOST_BYTES as u64 + 1)
        .read_to_end(&mut text)
        .ok()?;
    let text = Some(text).filter(|text| text.len() <= MOST_BYTES)?;
    serde_json::from_slice(&text).ok()
}

fn write(records: &Inside, session: &str, record: &Record) -> anyhow::Result<()> {
    let text = serde_json::to_vec(record)?;
    anyhow::ensure!(text.len() <= MOST_BYTES, "the record is too long");
    let staged = format!(".{session}.json.{}.tmp", hex(&random::<8>()?));
    let flags = OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL;
    let mut file = records.file_with(&staged, flags, Mode::RUSR | Mode::WUSR)?;
    let written = file
        .write_all(&text)
        .and_then(|()| file.sync_all())
        .and_then(|()| records.rename(&staged, &format!("{session}.json")));
    if written.is_err() {
        let _ = records.remove(&*staged); // What counts is the error.
    }
    Ok(written?)
}

impl Allowed {
    pub fn new(given: Given) -> Self {
        let words = Words {
            all: given.words.join("\n"),
            is_new: false,
        };
        Self {
            given,
            clock: Instant::now(),
            words: Mutex::new(words),
            is_over: AtomicBool::new(false),
            has_worked: AtomicBool::new(false),
            state: tokio::sync::Mutex::default(),
        }
    }

    fn is_stopped(&self) -> bool {
        *self.given.stop.borrow()
    }

    /// Tells the check how things stand now.
    fn now<T>(&self, tells: impl FnOnce(&Now) -> T) -> T {
        let words = self.words.lock().unwrap_or_else(PoisonError::into_inner);
        let words = words.all.clone();
        tells(&Now {
            words: &words,
            cancelled: self.is_stopped(),
            left_s: f64::INFINITY,
            clock_s: self.clock.elapsed().as_secs_f64(),
        })
    }

    /// The user added words, so the next question is about all of them.
    pub fn added(&self, words: &str) {
        let mut all = self.words.lock().unwrap_or_else(PoisonError::into_inner);
        all.all.push('\n');
        all.all.push_str(words);
        all.is_new = true;
    }

    fn has_new_words(&self) -> bool {
        let mut words = self.words.lock().unwrap_or_else(PoisonError::into_inner);
        std::mem::take(&mut words.is_new)
    }

    fn work(&self) -> Work {
        let root = fs::canonicalize(&self.given.workspace);
        let root = root.unwrap_or_else(|_| self.given.workspace.clone());
        Work {
            root: root.to_string_lossy().into_owned(),
            ..Work::default()
        }
    }

    async fn begun(&self) -> Check {
        let (records, session) = (self.given.records.clone(), self.given.session.clone());
        let prior = spawn_blocking(move || read(&records, &session?)).await;
        let prior = prior.ok().flatten().filter(|prior| {
            prior.version == VERSION && prior.run != self.given.run && prior.pending.is_empty()
        });
        let left = prior.map(|prior| (prior.task, prior.unfinished_goal));
        let left = left.unwrap_or_default();
        let left = (&*left.0, &*left.1);
        Check::new(self.work(), &self.given.history, left, self.given.model_s)
    }

    /// Does `work` with the request's check. None: the request is over.
    async fn with<T>(&self, work: impl AsyncFnOnce(&mut Check) -> T) -> Option<T> {
        let mut state = self.state.lock().await;
        if self.is_over.load(Ordering::Relaxed) {
            return None;
        }
        if state.check.is_none() {
            state.check = Some(self.begun().await);
        }
        let check = state.check.as_mut()?;
        if self.has_new_words() {
            check.added();
        }
        Some(work(check).await)
    }

    /// What the words ask for. The model is asked unless it was about the same words. None: the request
    /// was stopped or is over, and nothing may begin any more.
    async fn label(&self, check: &mut Check) -> Option<String> {
        let mut step = self.now(|now| check.begin(now));
        loop {
            if let Step::Done(label) = step {
                return (!self.is_stopped()).then_some(label);
            }
            let asks = self.given.calls.holding(self.asks(check));
            let mut stop = self.given.stop.clone();
            let next = tokio::select! {
                biased;
                _ = stop.wait_for(|is_set| *is_set) => None,
                next = asks => next.flatten(),
            };
            let Some(next) = next else {
                self.now(|now| check.answered(&Reply::Cancelled, now));
                return None;
            };
            step = next;
        }
    }

    /// Asks the model until the check wants no more of it. None: nothing is asked any more.
    async fn asks(&self, check: &mut Check) -> Option<Step> {
        let mut step = self.now(|now| check.turn(now));
        while let Step::Ask {
            mut question,
            seconds,
            tokens,
        } = step
        {
            let (messages, tool) = (question["messages"].take(), question["tools"][0].take());
            let patience = Duration::try_from_secs_f64(seconds).unwrap_or(Duration::MAX);
            let question = Question::of_ours(messages, tool, tokens.into(), patience);
            let reply = match self.given.calls.asked(&question).await {
                Ok(said) => Reply::Said(said),
                Err(Failed::Stopped) => return None,
                Err(_) => Reply::Failed,
            };
            step = self.now(|now| check.answered(&reply, now));
        }
        Some(step)
    }

    /// The answer to the engine about an edit or a command.
    pub fn answer(&self, name: &str, args: &Object) -> Value {
        if self.is_stopped() || self.is_over.load(Ordering::Relaxed) {
            return json!({"ok": false, "text": STOPPED, "reason": "cancelled"});
        }
        let answer = self.work().answer(name, args);
        self.has_worked
            .fetch_or(answer["ok"] == true, Ordering::Relaxed);
        answer
    }

    /// What the words ask for, and what the check read in them, for the tools beside the engine.
    pub async fn scope(&self) -> (String, Object) {
        let scope = self.with(async |check| {
            let label = self.label(check).await?;
            let task = check.work.task.0.iter();
            let task = task.map(|(key, value)| (key.clone(), value.clone().into()));
            Some((label, task.collect()))
        });
        scope
            .await
            .flatten()
            .unwrap_or_else(|| (web::STOPPED.to_owned(), Object::new()))
    }

    /// How the check went, in numbers and fixed words, for the usage page.
    pub async fn intent(&self) -> Object {
        let state = self.state.lock().await;
        let check = state.check.as_ref();
        check.map(|check| check.metrics.clone()).unwrap_or_default()
    }

    /// Keeps whether the request's work is done, for a later "go on", and nothing after it.
    pub async fn ended(&self, is_complete: bool) {
        self.is_over.store(true, Ordering::Relaxed);
        let state = self.state.lock().await;
        let check = state.check.as_ref();
        let has_worked = self.has_worked.load(Ordering::Relaxed);
        let session = self.given.session.clone();
        let Some(session) = session.filter(|_| has_worked || check.is_some()) else {
            return;
        };
        let task = |name: &str| check.map_or("", |check| check.work.task.get(name));
        let task_key = {
            let words = self.words.lock().unwrap_or_else(PoisonError::into_inner);
            digest(match task("words") {
                "" => &words.all,
                words => words,
            })
        };
        let mut record = Record {
            version: VERSION,
            run: self.given.run.clone(),
            task: task_key.clone(),
            unfinished_goal: String::new(),
            pending: String::new(),
            unresolved: false,
            effects: Vec::new(),
            checks: Vec::new(),
            intent: check.map(|check| check.metrics.clone()).unwrap_or_default(),
            sequence: 0,
            revision: String::new(),
            builds: Vec::new(),
            stale_builds: Vec::new(),
            write_refused: false,
            refused_targets: Vec::new(),
            prior_project: String::new(),
            prior_project_file: false,
            reviews: Object::new(),
        };
        if !is_complete && (has_worked || !matches!(task("site"), "" | "none")) {
            record.unfinished_goal = match task("goal") {
                "" => task_key,
                goal => goal.to_owned(),
            };
        }
        let records = self.given.records.clone();
        let written = spawn_blocking(move || write(&records, &session, &record)).await;
        if !matches!(written, Ok(Ok(()))) {
            let words = "What a request left to do could not be kept";
            Event::new(Level::Warning, "web.goal.unwritten", words).write();
        }
    }
}

#[cfg(test)]
mod tests {
    use jarvis_model::stand::{Does, Stand, calls};
    use jarvis_system::folder::Private;
    use serde_json::json;

    use super::*;

    const CHAT: &str = "20261222-101500-aaaaaa";
    const WORDS: &str = "Make a page about the pier in the folder pier.";

    fn says(label: &str) -> Does {
        answers(&json!({"label": label}))
    }

    fn rules_out_changes() -> Does {
        answers(&json!({"label": "READ", "no_changes": true, "limit_words": "only tell me"}))
    }

    fn answers(args: &Value) -> Does {
        let args = args.to_string();
        let call = json!({"id": "c", "type": "function", "function": {"name": "workspace_intent", "arguments": args}});
        let message = json!({"role": "assistant", "content": null, "tool_calls": [call]});
        let said = json!({"choices": [{"message": message, "finish_reason": "tool_calls"}]});
        Does::Says(200, said.to_string())
    }

    struct Place {
        folder: Private,
        stop: watch::Sender<bool>,
    }

    impl Place {
        fn new() -> Self {
            let folder = Private::new(&std::env::temp_dir(), "jarvis-web-").unwrap();
            fs::create_dir(folder.path().join("files")).unwrap();
            Self {
                folder,
                stop: watch::Sender::new(false),
            }
        }

        async fn allowed(&self, run: &str, words: &str, does: Vec<Does>) -> (Allowed, Stand) {
            let (calls, _, stand, _) = calls(does, 1).await;
            let said = |role: &str, content: &str| Message {
                role: role.to_owned(),
                content: content.to_owned(),
                stopped: false,
                acted: role == "assistant",
            };
            let allowed = Allowed::new(Given {
                calls,
                model_s: 5.0,
                workspace: self.folder.path().join("files"),
                records: Inside::root(self.folder.path()).unwrap().into(),
                session: Some(CHAT.to_owned()),
                run: run.to_owned(),
                history: vec![said("user", WORDS), said("assistant", "Half of it.")],
                words: vec![words.to_owned()],
                stop: self.stop.subscribe(),
            });
            (allowed, stand)
        }

        fn record(&self) -> Value {
            let file = self.folder.path().join(format!("{CHAT}.json"));
            fs::read(file).map_or(Value::Null, |text| serde_json::from_slice(&text).unwrap())
        }
    }

    fn edit() -> Object {
        let args = json!({"path": "pier/index.html", "content": "x"});
        args.as_object().cloned().unwrap()
    }

    #[tokio::test]
    async fn an_edit_or_a_command_asks_nothing_and_a_question_is_asked_once_for_the_same_words() {
        let place = Place::new();
        let does = vec![says("CHANGE"), rules_out_changes()];
        let (allowed, stand) = place.allowed("r", "Write the page.", does).await;
        let command = json!({"command": "make"});
        for _ in 0..2 {
            assert_eq!(allowed.answer("write_file", &edit())["ok"], true);
            let command = allowed.answer("run_command", command.as_object().unwrap());
            assert_eq!(command, json!({"ok": true}));
        }
        assert_eq!(stand.asked().len(), 0);
        for _ in 0..2 {
            assert_eq!(allowed.scope().await.0, "CHANGE");
        }
        assert_eq!(stand.asked().len(), 1);
        allowed.added("No, only tell me what is in it.");
        assert_eq!(allowed.scope().await.0, "READ");
        let asked = stand.asked();
        assert_eq!(asked.len(), 2);
        assert!(asked[1]["messages"].to_string().contains("only tell me"));
        assert_eq!(allowed.intent().await["calls"], 2);
        // What the words rule out is for the model to keep to.
        assert_eq!(allowed.answer("write_file", &edit())["ok"], true);
    }

    #[tokio::test]
    async fn a_stop_ends_the_question_and_what_comes_after_it() {
        let place = Place::new();
        let (allowed, _stand) = place
            .allowed("r", "Publish the page.", vec![Does::Hangs(String::new())])
            .await;
        let ((scope, _), ()) = tokio::join!(allowed.scope(), async {
            tokio::time::sleep(Duration::from_millis(50)).await;
            // An edit does not wait for the question.
            assert_eq!(allowed.answer("write_file", &edit())["ok"], true);
            place.stop.send_replace(true);
        });
        assert!(
            allowed.clock.elapsed() < Duration::from_secs(2),
            "it waits for no answer"
        );
        assert_eq!(scope, "STOPPED");
        let command = json!({"command": "make"});
        let command = allowed.answer("run_command", command.as_object().unwrap());
        assert_eq!(command["reason"], "cancelled");
        place.stop.send_replace(false);
        allowed.ended(false).await;
        let late = allowed.answer("write_file", &edit());
        assert_eq!(
            (&late["ok"], &late["reason"]),
            (&json!(false), &json!("cancelled"))
        );
        assert_eq!(allowed.scope().await, ("STOPPED".to_owned(), Object::new()));
    }

    #[tokio::test]
    async fn the_next_request_goes_on_with_what_was_left_to_do() {
        let place = Place::new();
        let (allowed, _stand) = place.allowed("r1", WORDS, Vec::new()).await;
        allowed.answer("write_file", &edit());
        allowed.ended(false).await;
        let left = place.record();
        assert_eq!((&left["run"], &left["version"]), (&json!("r1"), &json!(2)));
        assert_eq!(left["unfinished_goal"], digest(WORDS));
        // Its words and the task before them are found by their digests alone.
        assert!(!left.to_string().contains("pier in the folder"));
        let (allowed, stand) = place.allowed("r2", "Go on.", vec![says("CHANGE")]).await;
        allowed.scope().await;
        let asked = stand.asked()[0]["messages"].to_string();
        assert!(asked.contains("unfinished_user") && asked.contains(WORDS));
        allowed.ended(true).await;
        assert_eq!(place.record()["unfinished_goal"], "");
        let mode = fs::metadata(place.folder.path().join(format!("{CHAT}.json"))).unwrap();
        assert_eq!(
            std::os::unix::fs::PermissionsExt::mode(&mode.permissions()) & 0o777,
            0o600
        );
        assert_eq!(fs::read_dir(place.folder.path()).unwrap().count(), 2);
    }

    #[tokio::test]
    async fn a_record_that_is_a_link_or_damaged_or_its_own_says_nothing() {
        let place = Place::new();
        let file = place.folder.path().join(format!("{CHAT}.json"));
        let record = |run: &str| {
            json!({"version": 2, "run": run, "task": digest(WORDS), "unfinished_goal": digest(WORDS)}).to_string()
        };
        let elsewhere = place.folder.path().join("files/record");
        fs::write(&elsewhere, record("r1")).unwrap();
        std::os::unix::fs::symlink(&elsewhere, &file).unwrap();
        for (content, goes_on) in [
            (None, false),
            (Some(record("r1")), true),
            (Some(record("r2")), false),
            (Some(record("r1") + &" ".repeat(MOST_BYTES)), false),
            (Some("{".to_owned()), false),
        ] {
            if let Some(content) = content {
                let _ = fs::remove_file(&file);
                fs::write(&file, content).unwrap();
            }
            let (allowed, stand) = place.allowed("r2", "Go on.", vec![says("CHANGE")]).await;
            allowed.scope().await;
            let asked = stand.asked()[0]["messages"][1].to_string();
            assert_eq!(asked.contains("unfinished_user"), goes_on, "{asked}");
        }
    }
}
