//! The tools the engine leaves to this server, run by a program of their own in a second sandbox of
//! the same profile (`crate::toolhost`).
//!
//! It is started once for a request, when it is first needed, and ends with it. What it says is data:
//! it runs only the calls it was given, and its questions are answered by this server's own record.

use std::{
    collections::{HashMap, HashSet},
    io,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use jarvis_contracts::{Json, TEXTS};
use jarvis_tools_web::{service::json as read_json, wire::Later};
use serde_json::{Map, Value, json};
use tokio::{
    sync::{OwnedSemaphorePermit, Semaphore, mpsc, oneshot},
    task::JoinHandle,
    time::{sleep, timeout},
};

use super::sandbox::{Engine, Input, Lines};

const SAID: Json = TEXTS.at("tools");
/// To start and to read the profile's settings.
const STARTS: Duration = Duration::from_secs(60);
/// It is killed when it does not end by itself.
const ENDS: Duration = Duration::from_secs(1);
/// To write what still waits, and to end, once nobody needs it any more.
const CLOSES: Duration = Duration::from_secs(2);
const LONGEST_LINE: usize = 16 * 1024 * 1024;
/// Bytes of the lines passed on that nobody took yet. No more is read until there is room.
const ROOM: usize = LONGEST_LINE;
/// What a short line counts at least: read, it takes more than its bytes.
const LEAST: usize = 1024;
/// Calls of one request.
const MOST_WAITING: usize = 8;

pub type Object = Map<String, Value>;

/// What the program asks this server.
pub trait Answers: Send + Sync {
    /// What the user's words ask for, and what the check read in them.
    fn scope(&self) -> Later<'_, (String, Object)>;
    /// Whether a reply says that all of a site is done.
    fn is_complete<'a>(&'a self, reply: &'a str) -> Later<'a, bool>;
    /// For each address that no call named why it may not be reached, or "".
    fn follow(&self, addresses: Vec<String>) -> Later<'_, Vec<String>>;
}

/// What it says, for the one that reads the engine's lines.
#[derive(Debug, PartialEq)]
pub enum Said {
    Ended {
        question: String,
        /// The ID that the model gave the call.
        call: String,
        result: Object,
    },
    /// A line about its work, not checked yet.
    Relayed(Relayed),
    /// What `finish` came to. `None` when it ended first.
    Finished(Option<Object>),
}

/// A line that takes room until it is dropped.
#[derive(Debug)]
pub struct Relayed {
    pub line: Object,
    _room: OwnedSemaphorePermit,
}

impl PartialEq for Relayed {
    fn eq(&self, other: &Self) -> bool {
        self.line == other.line
    }
}

/// A call of the engine.
pub struct Call<'a> {
    pub question: &'a str,
    pub call: &'a str,
    pub name: &'a str,
    pub args: &'a Object,
    /// The revision at which the engine read all of the file it changes, if it did.
    pub read: Option<&'a str>,
}

/// Why a tool may not run now.
pub struct Barred {
    pub text: String,
    /// In one word.
    pub reason: &'static str,
}

/// More calls wait than an engine ever makes at once, or the program did not start.
#[derive(Debug, PartialEq)]
pub struct NoTools;

/// The result of a call that did not run, or of which nobody knows what it did.
pub fn failed(text: &str, has_started: bool, reason: &str) -> Object {
    let result = json!({
        "ok": false,
        "started": has_started,
        "uncertain": has_started,
        "reason": reason,
        "text": text,
        "origin": "own",
    });
    result.as_object().cloned().unwrap_or_default()
}

/// The names of the described tools, or only those that change something.
pub fn named(tools: &Value, only_acting: bool) -> HashSet<String> {
    let tools = tools.as_array().into_iter().flatten();
    let tools = tools.filter(|tool| tool.is_object());
    let tools = tools.filter(|tool| !only_acting || tool["effect"] == true);
    let names = tools.map(|tool| tool["schema"]["function"]["name"].as_str());
    names
        .map(|name| name.unwrap_or_default().to_owned())
        .collect()
}

/// The calls that wait for their result.
#[derive(Default)]
struct Open {
    calls: HashMap<String, String>,
    /// How often it was asked how its work went, and did not say so yet.
    finishes: usize,
    /// It ended: what is asked now gets no answer.
    is_gone: bool,
}

struct Shared {
    open: Mutex<Open>,
    said: mpsc::UnboundedSender<Said>,
    answers: Arc<dyn Answers>,
}

impl Shared {
    fn open(&self) -> MutexGuard<'_, Open> {
        self.open.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn ended(&self, question: &str, result: Object) {
        let Some(call) = self.open().calls.remove(question) else {
            return; // no such call was made
        };
        let _ = self.said.send(Said::Ended {
            question: question.to_owned(),
            call,
            result,
        });
    }

    /// The program is gone. Nobody knows what became of the calls it had.
    fn is_over(&self) {
        let left = {
            let mut open = self.open();
            if std::mem::replace(&mut open.is_gone, true) {
                return;
            }
            open.calls.keys().cloned().collect::<Vec<_>>()
        };
        for question in left {
            let result = failed(const { SAID.at("lost").words() }, true, "cancelled");
            self.ended(&question, result);
        }
        let _ = self.said.send(Said::Finished(None));
    }
}

/// A line for the program, and the place of an answer until that is written.
type Line = (Value, Option<OwnedSemaphorePermit>);

/// The program while it runs.
struct Host {
    /// Its input ends when this is dropped.
    lines: mpsc::UnboundedSender<Line>,
    /// Says that nobody needs it any more.
    closes: Option<oneshot::Sender<()>>,
    reads: JoinHandle<()>,
    /// What it offers, once it is ready.
    ready: Option<oneshot::Receiver<Object>>,
}

impl Drop for Host {
    fn drop(&mut self) {
        self.reads.abort(); // and with it goes its keeper
    }
}

/// Starts the program, once.
pub type Starts = Box<dyn FnOnce() -> Later<'static, io::Result<Engine>> + Send + Sync>;

/// One request's tools.
pub struct Tools {
    starts: Option<Starts>,
    /// What the program is told first.
    setup: Object,
    names: HashSet<String>,
    acting: HashSet<String>,
    shared: Arc<Shared>,
    host: Option<Host>,
    /// Calls for `begin`.
    together: Vec<Object>,
    /// What it is told as soon as it runs.
    first: Vec<Value>,
}

impl Tools {
    pub fn new(
        starts: Starts,
        setup: Object,
        answers: Arc<dyn Answers>,
        said: mpsc::UnboundedSender<Said>,
    ) -> Self {
        Self {
            starts: Some(starts),
            setup,
            names: HashSet::new(),
            acting: HashSet::new(),
            shared: Arc::new(Shared {
                open: Mutex::default(),
                said,
                answers,
            }),
            host: None,
            together: Vec::new(),
            first: Vec::new(),
        }
    }

    pub fn setup(&self) -> &Object {
        &self.setup
    }

    /// Which tools the engine was offered. No other runs.
    pub fn offer(&mut self, tools: &Value) {
        self.names = named(tools, false);
        self.acting = named(tools, true);
    }

    pub fn has(&self, name: &str) -> bool {
        self.names.contains(name)
    }

    /// Whether a tool changes something.
    pub fn acts(&self, name: &str) -> bool {
        self.acting.contains(name)
    }

    /// The names of those that do.
    pub fn acting(&self) -> impl Iterator<Item = &String> {
        self.acting.iter()
    }

    #[cfg(test)]
    pub fn is_running(&self) -> bool {
        self.host.is_some()
    }

    /// Starts the program and returns the instructions and tools it offers.
    pub async fn describe(&mut self) -> Result<Object, NoTools> {
        self.setup.insert("describe".into(), true.into());
        self.warm().await?;
        let ready = self.host.as_mut().and_then(|host| host.ready.take());
        let ready = ready.ok_or(NoTools)?;
        let ready = timeout(STARTS, ready).await;
        let said = ready.ok().and_then(Result::ok);
        said.filter(|said| !said.is_empty()).ok_or(NoTools)
    }

    /// Starts the program, unless it runs: a call of it is about to come.
    pub async fn warm(&mut self) -> Result<(), NoTools> {
        if self.host.is_none() {
            let starts = self.starts.take().ok_or(NoTools)?;
            let engine = starts().await.map_err(|_| NoTools)?;
            let (lines, to_write) = mpsc::unbounded_channel();
            let (is_ready, ready) = oneshot::channel();
            let _ = lines.send((self.setup.clone().into(), None));
            for line in self.first.drain(..) {
                let _ = lines.send((line, None));
            }
            let (closes, closed) = oneshot::channel();
            let reader = Reader {
                shared: self.shared.clone(),
                lines: lines.downgrade(),
                is_ready: Some(is_ready),
                was_asked: false,
                answers: Arc::new(Semaphore::new(1)),
                room: Arc::new(Semaphore::new(ROOM)),
            };
            self.host = Some(Host {
                lines,
                closes: Some(closes),
                reads: tokio::spawn(run(engine, to_write, closed, reader)),
                ready: Some(ready),
            });
        }
        Ok(())
    }

    fn write(&self, line: Value) {
        if let Some(host) = &self.host {
            let _ = host.lines.send((line, None));
        }
    }

    /// Has a call ready for `begin`. Its result, or that nobody knows it, is said later.
    ///
    /// `heard` is the outside text of the request that the tools do not know yet. It is emptied once
    /// they are told. `marks` is what this server knows of outside text in all. `barred` says why a
    /// tool may not run now, when it changes something and when it does not.
    pub async fn start(
        &mut self,
        call: Call<'_>,
        heard: &mut Vec<Value>,
        marks: Value,
        barred: impl FnOnce(&str, bool) -> Option<Barred>,
    ) -> Result<(), NoTools> {
        let Call {
            question,
            call,
            name,
            args,
            read,
        } = call;
        {
            let mut open = self.shared.open();
            if open.calls.len() >= MOST_WAITING || open.calls.contains_key(question) {
                return Err(NoTools);
            }
            open.calls.insert(question.to_owned(), call.to_owned());
        }
        let no = |text: &str| failed(text, false, "denied");
        if !self.has(name) {
            let result = no(const { SAID.at("unknown").words() });
            self.shared.ended(question, result);
            return Ok(());
        }
        if let Some(Barred { text, reason }) = barred(name, self.acting.contains(name)) {
            self.shared.ended(question, failed(&text, false, reason));
            return Ok(());
        }
        self.warm().await?;
        if self.shared.open().is_gone {
            // A call begun before it ended was answered then.
            let result = no(const { SAID.at("over").words() });
            self.shared.ended(question, result);
            return Ok(());
        }
        let mut asked = Object::from_iter([
            ("id".to_owned(), question.into()),
            ("name".to_owned(), name.into()),
            ("args".to_owned(), args.clone().into()),
        ]);
        if let Some(read) = read.filter(|read| !read.is_empty()) {
            asked.insert("read".to_owned(), read.into());
        }
        asked.insert("heard".to_owned(), std::mem::take(heard).into());
        asked.insert("marks".to_owned(), marks);
        self.together.push(asked);
        Ok(())
    }

    /// Runs the calls that are ready. All of them are decided there before the first one runs.
    pub fn begin(&mut self) {
        let mut following = self.together.len();
        for mut call in std::mem::take(&mut self.together) {
            following -= 1;
            call.insert("following".to_owned(), following.into());
            self.write(json!({"call": call}));
        }
    }

    /// Tells what the user added: a place named in it is the user's.
    pub fn added(&mut self, words: &str) {
        let before = self.setup.get("words").and_then(Value::as_str);
        let all = format!("{}\n{words}", before.unwrap_or_default());
        self.setup.insert("words".into(), all.into());
        self.write(json!({"words": words}));
    }

    /// Tells what became of a download that this server made. A file of the workspace may be new.
    pub fn fetched(&mut self, path: &str, how: &str) {
        let line = json!({"fetched": {"path": path, "how": how}});
        if self.host.is_some() {
            self.write(line);
        } else {
            self.first.push(line);
        }
    }

    /// Passes on what the program asked about a video.
    pub fn watched(&self, answer: Value) {
        self.write(json!({"watched": answer}));
    }

    /// Has one call stop, or never begin if it still waits there.
    pub fn cancel(&self, question: &str) {
        let is_open = self.shared.open().calls.contains_key(question);
        if is_open {
            self.write(json!({"cancel": question}));
        }
    }

    /// Has whatever runs there stop, and nothing begin any more.
    pub fn stop(&self) {
        let is_idle = self.shared.open().calls.is_empty();
        if !is_idle {
            self.write(json!({"stop": true}));
        }
    }

    /// Asks how its work went and, with `site`, what becomes of one it built. The answer is said.
    pub async fn finish(
        &mut self,
        reply: &str,
        is_complete: bool,
        site: bool,
    ) -> Result<(), NoTools> {
        self.warm().await?;
        {
            let mut open = self.shared.open();
            if open.is_gone {
                return Err(NoTools); // It said already that it is over.
            }
            open.finishes += 1;
        }
        self.write(json!({"finish": reply, "complete": is_complete, "site": site}));
        Ok(())
    }

    /// Ends the program, and with its sandbox all it started: by force when it does not take what waits
    /// for it.
    pub async fn close(&mut self) {
        self.starts = None; // It holds the open end of the log, whose reader waits for that to go.
        self.write(json!({"stop": true}));
        let Some(mut host) = self.host.take() else {
            return;
        };
        drop(std::mem::replace(
            &mut host.lines,
            mpsc::unbounded_channel().0,
        ));
        if let Some(closes) = host.closes.take() {
            let _ = closes.send(());
        }
        let _ = (&mut host.reads).await;
    }
}

/// Reads what the program says until it ends, or says something that is not its own.
async fn run(
    Engine {
        input,
        output,
        keeper,
    }: Engine,
    to_write: mpsc::UnboundedReceiver<Line>,
    closed: oneshot::Receiver<()>,
    mut reader: Reader,
) {
    let mut output = output;
    output.no_longer(LONGEST_LINE);
    let ends = {
        let writes = writes(input, to_write);
        tokio::pin!(writes);
        let reads = reader.reads(&mut output);
        tokio::pin!(reads);
        let is_late = async {
            let _ = closed.await;
            sleep(CLOSES).await;
        };
        tokio::select! {
            is_well = &mut reads => is_well,
            // Its input is at its end, or closed: it has a moment to say the last of it.
            is_well = &mut writes => is_well && timeout(ENDS, reads).await.unwrap_or(false),
            () = is_late => false,
        }
    };
    drop(output);
    // What was not seen to end is over for this request all the same.
    let _ = keeper.end(if ends { ENDS } else { Duration::ZERO }).await;
    reader.shared.is_over();
}

/// Writes the lines to the program. Returns false when it does not take them.
async fn writes(mut input: Input, mut lines: mpsc::UnboundedReceiver<Line>) -> bool {
    while let Some((line, _place)) = lines.recv().await {
        let line = format!("{line}\n");
        match input.write(line.as_bytes()).await {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::TimedOut => return false,
            Err(_) => return true, // it ended, which its output tells
        }
    }
    true
}

struct Reader {
    shared: Arc<Shared>,
    lines: mpsc::WeakUnboundedSender<Line>,
    is_ready: Option<oneshot::Sender<Object>>,
    /// Whether it asked if a site is complete. It may once: each time costs a question to the model.
    was_asked: bool,
    /// The place for the one answer that may wait to be written.
    answers: Arc<Semaphore>,
    /// What the lines passed on may take.
    room: Arc<Semaphore>,
}

impl Reader {
    /// Returns whether all it said was its own to say.
    async fn reads(&mut self, output: &mut Lines) -> bool {
        loop {
            let line = match output.next().await {
                Ok(Some(line)) => line,
                Ok(None) => return true,
                Err(_) => return false,
            };
            let Some(message) = read_json::<Value>(&line) else {
                return false;
            };
            if let Value::Object(message) = message {
                self.line(message, line.len()).await;
            }
        }
    }

    /// Nothing more is read while an answer waits: a program that asks and does not read would fill the
    /// memory.
    async fn answer(&self, answer: Value) {
        let place = self.answers.clone().acquire_owned().await.ok();
        if let Some(lines) = self.lines.upgrade() {
            let _ = lines.send((answer, place));
        }
    }

    async fn line(&mut self, mut message: Object, size: usize) {
        let object = |value: Value| match value {
            Value::Object(value) => value,
            _ => Object::new(),
        };
        if let Some(offers) = message.remove("ready") {
            if let Some(is_ready) = self.is_ready.take() {
                let _ = is_ready.send(object(offers));
            }
        } else if let Some(result) = message.remove("result") {
            let mut result = object(result);
            let question = result.remove("id").unwrap_or_default();
            self.shared
                .ended(question.as_str().unwrap_or_default(), result);
        } else if let Some(finished) = message.remove("finished") {
            let left = self.shared.open().finishes.checked_sub(1);
            let Some(left) = left else {
                return; // nobody asked
            };
            self.shared.open().finishes = left;
            let finished = Said::Finished(Some(object(finished)));
            let _ = self.shared.said.send(finished);
        } else if message.contains_key("scope") {
            let (label, task) = self.shared.answers.scope().await;
            self.answer(json!({"scoped": {"label": label, "task": task}}))
                .await;
        } else if let Some(reply) = message.get("verify") {
            let reply = reply.as_str().unwrap_or_default();
            let is_complete = !std::mem::replace(&mut self.was_asked, true)
                && self.shared.answers.is_complete(reply).await;
            self.answer(json!({"verified": is_complete})).await;
        } else if let Some(asked) = message.get("leaves") {
            let asked = asked.as_array().into_iter().flatten();
            let named =
                asked.map(|one| one.as_str().map_or_else(|| one.to_string(), str::to_owned));
            let left = self.shared.answers.follow(named.collect()).await;
            self.answer(json!({"left": left})).await;
        } else if !message.is_empty() {
            let takes = u32::try_from(size.clamp(LEAST, ROOM)).unwrap_or(u32::MAX);
            let room = self.room.clone().acquire_many_owned(takes).await;
            if let Ok(_room) = room {
                let line = Relayed {
                    line: message,
                    _room,
                };
                let _ = self.shared.said.send(Said::Relayed(line));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use tokio::{sync::mpsc::UnboundedReceiver, time::Instant};

    use super::{
        super::{described::Described, sandbox},
        *,
    };

    struct Server;

    impl Answers for Server {
        fn scope(&self) -> Later<'_, (String, Object)> {
            Box::pin(async { ("CHANGE".to_owned(), Object::new()) })
        }

        fn is_complete<'a>(&'a self, reply: &'a str) -> Later<'a, bool> {
            Box::pin(async move { reply == "Done." })
        }

        fn follow(&self, addresses: Vec<String>) -> Later<'_, Vec<String>> {
            Box::pin(async move { addresses.iter().map(|it| format!("no {it}")).collect() })
        }
    }

    /// Tools that a shell script stands in for.
    fn tools(script: &str) -> (Tools, UnboundedReceiver<Said>) {
        tools_of(script, Arc::new(Server))
    }

    fn tools_of(script: &str, server: Arc<dyn Answers>) -> (Tools, UnboundedReceiver<Said>) {
        let script = script.to_owned();
        let starts: Starts = Box::new(move || {
            let command = ["/bin/sh", "-c", &script].map(Into::into);
            let quiet = std::fs::File::options().write(true).open("/dev/null");
            Box::pin(async move { sandbox::start(&command, None, quiet?.into()).await })
        });
        let (said, comes) = mpsc::unbounded_channel();
        let setup = json!({"words": "herons"}).as_object().unwrap().clone();
        let mut tools = Tools::new(starts, setup, server, said);
        let tool = |name: &str, effect: bool| json!({"effect": effect, "schema": {"function": {"name": name}}});
        tools.offer(&json!([
            tool("web_search", false),
            tool("memory_save", true),
            5
        ]));
        (tools, comes)
    }

    async fn next(comes: &mut UnboundedReceiver<Said>) -> Said {
        let said = timeout(Duration::from_secs(20), comes.recv()).await;
        said.unwrap().unwrap()
    }

    async fn asks(tools: &mut Tools, question: &str, name: &str, no: &str) -> Vec<Value> {
        let mut heard = vec![json!({"origin": "web", "text": "a page"})];
        let args = Object::new();
        let call = Call {
            question,
            call: "call_1",
            name,
            args: &args,
            read: (name == "memory_save").then_some("r1"),
        };
        let barred = |name: &str, acts: bool| {
            (acts && !no.is_empty()).then(|| Barred {
                text: format!("{name}: {no}"),
                reason: "action_limit",
            })
        };
        let started = tools.start(call, &mut heard, json!({"outside": ["web"]}), barred);
        started.await.unwrap();
        tools.begin();
        heard
    }

    fn ended(question: &str, result: Object) -> Said {
        Said::Ended {
            question: question.to_owned(),
            call: "call_1".to_owned(),
            result,
        }
    }

    const ECHO: &str = r#"while read -r line; do echo "{\"told\": $line}"; done"#;

    async fn echoed(comes: &mut UnboundedReceiver<Said>) -> Value {
        match next(comes).await {
            Said::Relayed(mut told) => told.line.remove("told").unwrap(),
            other => panic!("{other:?}"),
        }
    }

    #[tokio::test]
    async fn a_call_is_told_with_what_was_heard_and_its_result_comes_back() {
        let (mut tools, mut comes) = tools(&format!(
            r#"read -r setup; echo '{{"ready": {{"prompt": "Be kind."}}}}'; echo "{{\"told\": $setup}}"
            read -r call; echo "{{\"told\": $call}}"
            echo '{{"result": {{"id": "other", "ok": true}}}}'
            echo '{{"result": {{"id": "q1", "ok": true, "text": "\ud83d"}}}}'; {ECHO}"#
        ));
        let offers = tools.describe().await.unwrap();
        assert_eq!(offers["prompt"], "Be kind.");
        let setup = echoed(&mut comes).await;
        assert_eq!(setup, json!({"words": "herons", "describe": true}));
        assert_eq!(
            asks(&mut tools, "q1", "web_search", "").await,
            [] as [Value; 0]
        );
        let told = json!({"call": {
            "id": "q1",
            "name": "web_search",
            "args": {},
            "heard": [{"origin": "web", "text": "a page"}],
            "marks": {"outside": ["web"]},
            "following": 0,
        }});
        assert_eq!(echoed(&mut comes).await, told);
        let result = json!({"ok": true, "text": "\u{fffd}"});
        let result = result.as_object().unwrap().clone();
        assert_eq!(next(&mut comes).await, ended("q1", result));
        tools.cancel("q1"); // it is over
        tools.stop();
        tools.added("in spring");
        assert_eq!(echoed(&mut comes).await, json!({"words": "in spring"}));
        tools.watched(json!({"text": "a heron"}));
        let told = json!({"watched": {"text": "a heron"}});
        assert_eq!(echoed(&mut comes).await, told);
        let finished = tools.finish("Done.", true, false).await;
        assert_eq!(finished, Ok(()));
        let told = json!({"finish": "Done.", "complete": true, "site": false});
        assert_eq!(echoed(&mut comes).await, told);
        tools.close().await;
        assert_eq!(echoed(&mut comes).await, json!({"stop": true}));
        assert_eq!(next(&mut comes).await, Said::Finished(None));
    }

    /// The program decides all of them before it runs the first, so it is told how many follow.
    #[tokio::test]
    async fn calls_that_begin_together_are_told_together() {
        let (mut tools, mut comes) = tools(&format!("read -r setup; {ECHO}"));
        let (args, mut heard) = (Object::new(), vec![]);
        for (question, read) in [("q1", None), ("q2", Some("r1")), ("q3", Some(""))] {
            let call = Call {
                question,
                call: "",
                name: "memory_save",
                args: &args,
                read,
            };
            let started = tools.start(call, &mut heard, Value::Null, |_, _| None);
            started.await.unwrap();
        }
        let waits = timeout(Duration::from_millis(100), comes.recv()).await;
        assert!(waits.is_err(), "one began before all were there");
        tools.begin();
        tools.begin(); // none is told twice
        tools.added("words");
        let mut told = Vec::new();
        for _ in 0..3 {
            let call = echoed(&mut comes).await["call"].take();
            told.push([
                call["id"].clone(),
                call["read"].clone(),
                call["following"].clone(),
            ]);
        }
        let whole = json!([["q1", null, 2], ["q2", "r1", 1], ["q3", null, 0]]);
        assert_eq!(json!(told), whole);
        assert_eq!(echoed(&mut comes).await, json!({"words": "words"}));
    }

    #[tokio::test]
    async fn what_may_not_run_never_reaches_the_tools() {
        let (mut tools, mut comes) = tools("exit 1");
        let heard = asks(&mut tools, "q1", "run_command", "").await;
        assert_eq!(heard.len(), 1, "the tools were not told");
        let no = failed("Not run: there is no such tool.", false, "denied");
        assert_eq!(next(&mut comes).await, ended("q1", no));
        asks(&mut tools, "q2", "memory_save", "enough").await;
        let no = failed("memory_save: enough", false, "action_limit");
        assert_eq!(next(&mut comes).await, ended("q2", no));
        assert!(!tools.is_running());
    }

    /// What starts it holds the open end of its log, which the end of a request waits for.
    #[tokio::test]
    async fn tools_that_nobody_needed_let_go_of_what_would_start_them() {
        let held = Arc::new(());
        let (kept, (said, _comes)) = (held.clone(), mpsc::unbounded_channel());
        let starts: Starts = Box::new(move || {
            let _kept = kept;
            Box::pin(async { Err(io::ErrorKind::NotFound.into()) })
        });
        let mut tools = Tools::new(starts, Object::new(), Arc::new(Server), said);
        tools.close().await;
        assert_eq!(Arc::strong_count(&held), 1);
    }

    #[tokio::test]
    async fn what_the_program_asks_is_answered_by_this_server() {
        let (mut tools, mut comes) = tools(&format!(
            r#"echo '{{"scope": 1}}'; echo '{{"leaves": ["a", 5]}}'; echo '{{"verify": "Done."}}'
            echo '{{"verify": "Done."}}'; read -r setup; {ECHO}"#
        ));
        tools.warm().await.unwrap();
        let mut told = Vec::new();
        for _ in 0..4 {
            told.push(echoed(&mut comes).await);
        }
        assert_eq!(
            told,
            [
                json!({"scoped": {"label": "CHANGE", "task": {}}}),
                json!({"left": ["no a", "no 5"]}),
                json!({"verified": true}),
                json!({"verified": false}), // only once
            ]
        );
    }

    #[tokio::test]
    async fn nobody_knows_what_a_call_did_whose_program_ended() {
        for script in [
            "read -r setup; read -r call",
            "read -r setup; read -r call; echo what; sleep 60",
            "read -r setup; read -r call; echo '{\"told\": 1}'; exec sleep 60",
        ] {
            let (mut tools, mut comes) = tools(script);
            asks(&mut tools, "q1", "memory_save", "").await;
            if script.contains("told") {
                echoed(&mut comes).await;
                let began = Instant::now();
                tools.close().await; // it does not read that it is to end
                assert!(began.elapsed() < Duration::from_secs(8));
            }
            let lost = failed(
                "The tools ended early. What this call did is unknown.",
                true,
                "cancelled",
            );
            assert_eq!(next(&mut comes).await, ended("q1", lost));
            assert_eq!(next(&mut comes).await, Said::Finished(None));
            if tools.is_running() {
                asks(&mut tools, "q2", "memory_save", "").await;
                let over = failed("Not run: the tools ended early.", false, "denied");
                assert_eq!(next(&mut comes).await, ended("q2", over));
            }
        }
    }

    /// Its answers are longer than a pipe takes.
    struct Long;

    impl Answers for Long {
        fn scope(&self) -> Later<'_, (String, Object)> {
            Box::pin(async { ("x".repeat(1 << 18), Object::new()) })
        }

        fn is_complete<'a>(&'a self, _reply: &'a str) -> Later<'a, bool> {
            Box::pin(async { false })
        }

        fn follow(&self, _addresses: Vec<String>) -> Later<'_, Vec<String>> {
            Box::pin(async { vec![] })
        }
    }

    #[tokio::test]
    async fn a_program_that_does_not_read_its_answers_is_not_read_on() {
        const ASKS: &str = r#"for i in 1 2 3; do echo '{"scope": 1}'; done; echo '{"told": 1}'"#;
        let (mut tools, mut comes) =
            tools_of(&format!("{ASKS}; exec cat >/dev/null"), Arc::new(Long));
        tools.warm().await.unwrap();
        assert_eq!(echoed(&mut comes).await, 1);

        let (mut tools, mut comes) = tools_of(&format!("{ASKS}; exec sleep 60"), Arc::new(Long));
        tools.warm().await.unwrap();
        let more = timeout(Duration::from_secs(1), comes.recv()).await;
        assert!(more.is_err(), "it was read on: {more:?}");
    }

    #[tokio::test]
    async fn a_program_that_reads_slowly_holds_up_nobody_at_the_end() {
        let (mut tools, mut comes) =
            tools(r#"echo '{"told": 1}'; while sleep 0.5; do head -c 100000 > /dev/null; done"#);
        tools.warm().await.unwrap();
        echoed(&mut comes).await;
        for _ in 0..100 {
            tools.added(&"x".repeat(100_000));
        }
        let closed = timeout(Duration::from_secs(20), tools.close()).await;
        assert!(closed.is_ok());
        assert_eq!(next(&mut comes).await, Said::Finished(None));
    }

    #[tokio::test]
    async fn lines_that_nobody_takes_do_not_pile_up() {
        let (mut tools, mut comes) = tools(
            r#"echo '{"finished": {}}'; exec awk 'BEGIN { for (i = 1; ; i++) print "{\"told\": " i "}" }'"#,
        );
        tools.warm().await.unwrap();
        let mut waits = 0;
        while comes.len() > waits || waits == 0 {
            waits = comes.len();
            tokio::time::sleep(Duration::from_millis(700)).await;
        }
        assert_eq!(waits, ROOM / LEAST);
        // It goes on where it was as they are taken, and nobody asked what its work came to.
        for number in 1..=2 * u64::try_from(waits).unwrap() {
            assert_eq!(echoed(&mut comes).await, number);
        }
    }

    #[tokio::test]
    async fn a_program_that_ended_is_not_asked_how_its_work_went() {
        let (mut tools, mut comes) = tools(r#"read -r setup; echo '{"ready": {}}'"#);
        tools.warm().await.unwrap();
        assert_eq!(next(&mut comes).await, Said::Finished(None));
        assert_eq!(tools.finish("Done.", true, true).await, Err(NoTools));
    }

    #[tokio::test]
    async fn a_line_that_is_too_long_ends_the_program() {
        let (mut tools, mut comes) = tools(
            r#"printf '{"told": "'; head -c 17000000 /dev/zero | tr '\0' x; echo '"}'; exec sleep 60"#,
        );
        tools.warm().await.unwrap();
        assert_eq!(next(&mut comes).await, Said::Finished(None));
    }

    #[tokio::test]
    async fn a_program_that_never_starts_offers_nothing() {
        let (mut tools, _comes) = tools("exit 0");
        assert_eq!(tools.describe().await, Err(NoTools));
        assert_eq!(tools.describe().await, Err(NoTools));
    }

    #[tokio::test]
    async fn what_a_profile_offers_is_asked_once_until_it_changes() {
        let place = jarvis_system::folder::Private::new(&std::env::temp_dir(), "jarvis-web-");
        let place = place.unwrap();
        let described = Described::default();
        const READY: &str = r#"{"ready": {"tools": [{"effect": true, "schema": {"function": {"name": "note_save"}}}]}}"#;
        for (script, is_there, runs) in [
            ("exit 0".to_owned(), false, true),
            (format!("echo '{READY}'; cat"), true, true),
            ("exit 0".to_owned(), true, false),
        ] {
            let (mut tools, _comes) = tools(&script);
            let said = described.of(&mut tools, place.path()).await;
            assert_eq!(said.is_ok(), is_there);
            assert_eq!(tools.is_running(), runs);
            assert_eq!(tools.has("note_save"), is_there);
            assert_eq!(tools.has("web_search"), !is_there, "no other tool runs");
        }
        std::fs::create_dir(place.path().join("config")).unwrap();
        std::fs::write(place.path().join("config/a"), "").unwrap();
        let (mut tools, _comes) = tools("exit 0");
        assert!(described.of(&mut tools, place.path()).await.is_err());
    }

    #[tokio::test]
    async fn only_so_many_calls_wait() {
        let (mut tools, _comes) = tools("exec sleep 60");
        for id in 0..MOST_WAITING {
            asks(&mut tools, &id.to_string(), "web_search", "").await;
        }
        let args = Object::new();
        for question in ["0", "more"] {
            let call = Call {
                question,
                call: "",
                name: "web_search",
                args: &args,
                read: None,
            };
            let mut heard = vec![];
            let started = tools.start(call, &mut heard, Value::Null, |_, _| None);
            assert_eq!(started.await, Err(NoTools));
        }
    }
}
