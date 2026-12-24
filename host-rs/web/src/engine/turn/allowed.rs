//! What the user's words let a request change.
//!
//! The gate decides (`jarvis_gate::web`). This asks the model for it, about the user's own words and
//! nothing else, and keeps for the next request of the chat what this one leaves to do.

use std::{
    fs,
    io::{self, Read as _, Write as _},
    path::{Path, PathBuf},
    sync::{Arc, Mutex, PoisonError},
    time::{Duration, Instant},
};

use jarvis_gate::web::{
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
const READ: &str = "READ";
const WORKSPACE: &str = "/workspace/";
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
    is_over: bool,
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

    fn is_file(&self, path: &str) -> bool {
        is_file(&self.given.workspace, path).unwrap_or_default()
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

    async fn begun(&self) -> Check {
        let (records, session) = (self.given.records.clone(), self.given.session.clone());
        let prior = spawn_blocking(move || read(&records, &session?)).await;
        let prior = prior.ok().flatten().filter(|prior| {
            prior.version == VERSION && prior.run != self.given.run && prior.pending.is_empty()
        });
        let root = fs::canonicalize(&self.given.workspace);
        let root = root.unwrap_or_else(|_| self.given.workspace.clone());
        let mut work = Work {
            root: root.to_string_lossy().into_owned(),
            ..Work::default()
        };
        let mut left = (String::new(), String::new());
        if let Some(prior) = prior {
            work.prior_project = prior.prior_project;
            work.prior_project_is_file = prior.prior_project_file;
            left = (prior.task, prior.unfinished_goal);
        }
        let left = (&*left.0, &*left.1);
        Check::new(work, &self.given.history, left, self.given.model_s)
    }

    /// Does `work` with the request's check. None: the request is over.
    async fn with<T>(&self, work: impl AsyncFnOnce(&mut Check) -> T) -> Option<T> {
        let mut state = self.state.lock().await;
        if state.is_over {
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
                self.now(|now| check.answered(&Reply::Cancelled, now, |path| self.is_file(path)));
                return None;
            };
            step = next;
        }
    }

    /// Asks the model until the check wants no more of it. None: nothing is asked any more.
    async fn asks(&self, check: &mut Check) -> Option<Step> {
        let is_file = |path: &str| self.is_file(path);
        let mut step = self.now(|now| check.turn(now, is_file));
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
            step = self.now(|now| check.answered(&reply, now, is_file));
        }
        Some(step)
    }

    /// The answer to the engine about an edit or a command.
    pub async fn answer(&self, name: &str, args: &Object) -> Value {
        let answer = self.with(async |check| {
            let scope = self.label(check).await?;
            Some(check.work.answer(&scope, name, args))
        });
        let stopped = || json!({"ok": false, "text": STOPPED, "reason": "cancelled"});
        answer.await.flatten().unwrap_or_else(stopped)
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
            .unwrap_or_else(|| (READ.to_owned(), Object::new()))
    }

    /// Whether an action was a separate artifact where the user asked for a site alone. It was
    /// refused, and the site is no less finished without it.
    pub async fn is_beyond_a_site(&self, action: &Object) -> bool {
        let state = self.state.lock().await;
        let is_alone = state
            .check
            .as_ref()
            .is_some_and(|check| check.work.task.is("site_only"));
        let words = |name: &str| action.get(name).and_then(Value::as_str).unwrap_or_default();
        let target = words("target");
        let target = target.strip_prefix(WORKSPACE).unwrap_or(target);
        // Of a path that leads out of the user's folder the first part says so.
        let mut folders = Vec::from_iter(target.starts_with('/').then_some(""));
        for part in target.split('/') {
            match part {
                "" | "." => {}
                ".." if folders.last().is_some_and(|last| *last != "..") => drop(folders.pop()),
                part => folders.push(part),
            }
        }
        is_alone
            && (folders.first() == Some(&"artifacts") || words("name").starts_with("artifact_"))
    }

    /// How the check went, in numbers and fixed words, for the usage page.
    pub async fn intent(&self) -> Object {
        let state = self.state.lock().await;
        let check = state.check.as_ref();
        check.map(|check| check.metrics.clone()).unwrap_or_default()
    }

    /// Keeps whether the request's work is done, for a later "go on", and nothing after it.
    pub async fn ended(&self, is_complete: bool) {
        let mut state = self.state.lock().await;
        state.is_over = true;
        let (Some(check), Some(session)) = (&state.check, self.given.session.clone()) else {
            return;
        };
        let task = &check.work.task;
        let words = match task.get("words") {
            "" => self.given.words.first().map_or("", String::as_str),
            words => words,
        };
        let task_key = digest(words);
        let mut record = Record {
            version: VERSION,
            run: self.given.run.clone(),
            task: task_key.clone(),
            unfinished_goal: String::new(),
            pending: String::new(),
            unresolved: false,
            effects: Vec::new(),
            checks: Vec::new(),
            intent: check.metrics.clone(),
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
        if !is_complete && check.work.lets_change() {
            let goal = task.0.get("goal").cloned();
            record.unfinished_goal = goal.unwrap_or(task_key);
            record.prior_project = check.work.project();
            record.prior_project_file = check.work.is_named_file(&record.prior_project);
        }
        let records = self.given.records.clone();
        let written = spawn_blocking(move || write(&records, &session, &record)).await;
        if !matches!(written, Ok(Ok(()))) {
            let words = "What a request left to do could not be kept";
            Event::new(Level::Warning, "web.goal.unwritten", words).write();
        }
    }
}

/// Whether a file is there, on a way without links: a command may have made one that leads out.
fn is_file(workspace: &Path, path: &str) -> io::Result<bool> {
    let mut folder = Inside::root(workspace)?;
    let mut parts = path.split('/').filter(|part| !matches!(*part, "" | "."));
    let Some(last) = parts.next_back() else {
        return Ok(false);
    };
    for part in parts {
        folder = folder.step(part)?;
    }
    Ok(folder.has_file(last))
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
        let args = json!({"label": label}).to_string();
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

    #[test]
    fn a_file_behind_a_link_is_not_there() {
        let folder = tempfile::tempdir().unwrap();
        let (inside, outside) = (folder.path().join("in"), folder.path().join("out"));
        fs::create_dir_all(inside.join("pier")).unwrap();
        fs::create_dir(&outside).unwrap();
        fs::write(inside.join("pier/a.txt"), "").unwrap();
        fs::write(outside.join("a.txt"), "").unwrap();
        std::os::unix::fs::symlink(&outside, inside.join("link")).unwrap();
        std::os::unix::fs::symlink(outside.join("a.txt"), inside.join("b.txt")).unwrap();
        let is = |path: &str| is_file(&inside, path).unwrap_or_default();
        assert!(is("pier/a.txt") && is("./pier//a.txt"));
        for path in [
            "link/a.txt",
            "b.txt",
            "../out/a.txt",
            "pier",
            "none/a.txt",
            "none",
            "",
        ] {
            assert!(!is(path), "{path}");
        }
        assert!(!inside.join("none").exists(), "a look makes no folder");
    }

    fn edit() -> Object {
        let args = json!({"path": "pier/index.html", "content": "x"});
        args.as_object().cloned().unwrap()
    }

    #[tokio::test]
    async fn the_model_is_asked_once_for_the_same_words_and_again_when_some_are_added() {
        let place = Place::new();
        let does = vec![says("CHANGE"), says("READ")];
        let (allowed, stand) = place.allowed("r", "Write the page.", does).await;
        for _ in 0..2 {
            assert_eq!(allowed.answer("write_file", &edit()).await["ok"], true);
        }
        assert_eq!(stand.asked().len(), 1);
        allowed.added("No, only tell me what is in it.");
        assert_eq!(allowed.answer("write_file", &edit()).await["ok"], false);
        let asked = stand.asked();
        assert_eq!(asked.len(), 2);
        assert!(asked[1]["messages"].to_string().contains("only tell me"));
        assert_eq!(allowed.scope().await.0, "READ");
        assert_eq!(allowed.intent().await["calls"], 2);
    }

    #[tokio::test]
    async fn a_stop_ends_the_question_and_what_comes_after_it() {
        let place = Place::new();
        let (allowed, _stand) = place
            .allowed("r", "Write the page.", vec![Does::Hangs(String::new())])
            .await;
        let args = edit();
        let (answer, ()) = tokio::join!(allowed.answer("write_file", &args), async {
            tokio::time::sleep(Duration::from_millis(50)).await;
            place.stop.send_replace(true);
        });
        assert!(
            allowed.clock.elapsed() < Duration::from_secs(2),
            "it waits for no answer"
        );
        assert_eq!(answer["ok"], false);
        // Reading alone would still let a command run.
        let command = json!({"command": "make"});
        let command = allowed.answer("run_command", command.as_object().unwrap());
        assert_eq!(command.await["reason"], "cancelled");
        allowed.ended(false).await;
        let late = allowed.answer("write_file", &args).await;
        assert_eq!(
            (&late["ok"], &late["reason"]),
            (&json!(false), &json!("cancelled"))
        );
        assert_eq!(allowed.scope().await, ("READ".to_owned(), Object::new()));
    }

    #[tokio::test]
    async fn a_command_gets_no_yes_once_the_model_is_asked_nothing_more() {
        let place = Place::new();
        let (allowed, _stand) = place.allowed("r", "Write the page.", Vec::new()).await;
        allowed.given.calls.close().await;
        let args = json!({"command": "make"});
        let answer = allowed.answer("run_command", args.as_object().unwrap());
        assert_eq!(answer.await["reason"], "cancelled");
    }

    #[tokio::test]
    async fn only_the_users_own_folder_of_artifacts_is_beyond_a_site() {
        let place = Place::new();
        let (allowed, _stand) = place.allowed("r", WORDS, Vec::new()).await;
        let is_beyond = async |target: &str, name: &str| {
            let action = json!({"target": target, "name": name});
            let action = action.as_object().unwrap();
            allowed.is_beyond_a_site(action).await
        };
        assert!(!is_beyond("artifacts/a.md", "write_file").await);
        let mut check = allowed.begun().await;
        check.work.task.set("site_only", "yes");
        allowed.state.lock().await.check = Some(check);
        for (target, name, is_one) in [
            ("artifacts/a.md", "write_file", true),
            ("/workspace/./x/../artifacts/a.md", "write_file", true),
            ("", "artifact_create", true),
            ("site/artifacts/a.md", "write_file", false),
            ("/artifacts/a.md", "write_file", false),
            ("../artifacts/a.md", "write_file", false),
        ] {
            assert_eq!(is_beyond(target, name).await, is_one, "{target} {name}");
        }
    }

    #[tokio::test]
    async fn the_next_request_goes_on_with_what_was_left_to_do() {
        let place = Place::new();
        let (allowed, _stand) = place.allowed("r1", WORDS, vec![says("CHANGE")]).await;
        allowed.answer("write_file", &edit()).await;
        allowed.ended(false).await;
        let left = place.record();
        assert_eq!((&left["run"], &left["version"]), (&json!("r1"), &json!(2)));
        assert_eq!(left["unfinished_goal"], digest(WORDS));
        // Its words and the task before them are found by their digests alone.
        assert!(!left.to_string().contains("pier in the folder"));
        let (allowed, stand) = place.allowed("r2", "Go on.", vec![says("CHANGE")]).await;
        allowed.answer("write_file", &edit()).await;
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
            allowed.answer("write_file", &edit()).await;
            let asked = stand.asked()[0]["messages"][1].to_string();
            assert_eq!(asked.contains("unfinished_user"), goes_on, "{asked}");
        }
    }
}
