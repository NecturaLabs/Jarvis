//! What a test from outside cannot see: who holds which lock when. The rest is in `tests/test_acp.py`,
//! which runs against this server, too (`tests/rust_acp_plugin.py`).

use std::{
    collections::BTreeSet,
    io::{self, PipeWriter, Write},
    path::Path,
    sync::{Arc, Mutex, mpsc},
    thread::{self, JoinHandle},
    time::Duration,
};

use serde_json::{Value, json};

use crate::{
    Agent, Agents, Announcement, Connection, Delivery, Limits, Picture, Planned, Pushes, Reply,
    Setup, Unmade,
    latch::{Latch, lock},
    server::Server,
    session::{Note, Session},
};

const LONG: Duration = Duration::from_secs(10);
/// For something to happen that should not.
const SHORT: Duration = Duration::from_millis(100);

type Answer = dyn Fn(&Played, &str, &Reply<'_>) -> String + Send + Sync;

/// The agent of every session.
struct Played {
    answer: Box<Answer>,
    asked: Mutex<Vec<String>>,
    forgotten: Mutex<usize>,
    /// Holds the reading of a picture, and `forget`.
    begun: Latch,
    go: Latch,
}

impl Agent for Arc<Played> {
    fn answer(&self, words: &str, _: &[Picture], reply: &Reply<'_>) -> Result<String, String> {
        lock(&self.asked).push(words.into());
        Ok((self.answer)(self, words, reply))
    }

    fn set_effort(&self, _: &str) {}
    fn set_folder(&self, _: &str) {}
    fn follow(&self, _: Planned) {}
    fn load(&self, _: &Path) {}

    fn save(&self, _: &Path) -> io::Result<()> {
        Ok(())
    }

    fn history(&self) -> Vec<(String, String)> {
        Vec::new()
    }

    fn forget(&self) {
        self.begun.set();
        self.go.wait(LONG);
        *lock(&self.forgotten) += 1;
    }
}

impl Agents for Arc<Played> {
    fn open(&self, _: &str, _: &str) -> Result<Arc<dyn Agent>, Unmade> {
        Ok(Arc::new(Arc::clone(self)))
    }

    fn picture(&self, _: Vec<u8>, _: &str) -> Result<Picture, String> {
        self.begun.set();
        self.go.wait(LONG);
        Err("No picture.".into())
    }

    fn audit(&self, _: Value) {}
}

/// T3 Code, which takes its time.
#[derive(Default)]
struct Slow {
    begun: Latch,
    go: Latch,
}

impl Pushes for Arc<Slow> {
    fn push(&self, _: &Announcement, projects: &BTreeSet<String>) -> io::Result<BTreeSet<String>> {
        self.begun.set();
        self.go.wait(LONG);
        Ok(projects.clone())
    }

    fn is_marked(&self, prompt: &str) -> bool {
        prompt.starts_with("PUSHED:")
    }

    fn verified(&self, prompt: &str) -> Option<Delivery> {
        let words = prompt.strip_prefix("PUSHED:")?.into();
        Some(Delivery {
            id: 1,
            at: 1,
            words,
        })
    }
}

/// What the server writes, line by line. A line with `held` in it waits for `go`.
struct Paper {
    lines: mpsc::Sender<Value>,
    held: &'static str,
    begun: Arc<Latch>,
    go: Arc<Latch>,
}

impl Write for Paper {
    fn write(&mut self, line: &[u8]) -> io::Result<usize> {
        let message: Value = serde_json::from_slice(line)?;
        if !self.held.is_empty() && message.to_string().contains(self.held) {
            self.begun.set();
            self.go.wait(LONG);
        }
        self.lines.send(message).map_err(io::Error::other)?;
        Ok(line.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// The app at the other end.
struct App {
    played: Arc<Played>,
    slow: Arc<Slow>,
    begun: Arc<Latch>,
    go: Arc<Latch>,
    connection: Arc<Connection>,
    to: Option<PipeWriter>,
    lines: mpsc::Receiver<Value>,
    seen: Vec<Value>,
    serving: Option<JoinHandle<io::Result<()>>>,
    asked: u64,
}

impl App {
    fn new(answer: impl Fn(&Played, &str, &Reply<'_>) -> String + Send + Sync + 'static) -> Self {
        Self::held("", answer)
    }

    fn held(
        held: &'static str,
        answer: impl Fn(&Played, &str, &Reply<'_>) -> String + Send + Sync + 'static,
    ) -> Self {
        let played = Arc::new(Played {
            answer: Box::new(answer),
            asked: Mutex::default(),
            forgotten: Mutex::default(),
            begun: Latch::default(),
            go: Latch::default(),
        });
        let slow = Arc::<Slow>::default();
        let (begun, go) = (Arc::<Latch>::default(), Arc::<Latch>::default());
        let (lines, seen) = mpsc::channel();
        let paper = Paper {
            lines,
            held,
            begun: Arc::clone(&begun),
            go: Arc::clone(&go),
        };
        let setup = Setup {
            agents: Arc::new(Arc::clone(&played)),
            version: String::new(),
            modes: Vec::new(),
            kept: None,
            news: None,
            pushes: Some(Arc::new(Arc::clone(&slow))),
            limits: Limits::default(),
        };
        let connection = Arc::new(Connection::new(paper, setup));
        let (from, to) = io::pipe().unwrap();
        let serving = Arc::clone(&connection);
        Self {
            played,
            slow,
            begun,
            go,
            connection,
            to: Some(to),
            lines: seen,
            seen: Vec::new(),
            serving: Some(thread::spawn(move || serving.serve(from))),
            asked: 0,
        }
    }

    fn server(&self) -> &Arc<Server> {
        &self.connection.0
    }

    fn send(&mut self, message: &Value) {
        let mut to = self.to.as_ref().unwrap();
        to.write_all(format!("{message}\n").as_bytes()).unwrap();
    }

    fn ask(&mut self, method: &str, params: &Value) -> u64 {
        self.asked += 1;
        let id = self.asked;
        self.send(&json!({"id": id, "method": method, "params": params}));
        id
    }

    fn answer(&mut self, id: u64) -> Value {
        loop {
            if let Some(found) = self.seen.iter().find(|message| message["id"] == id) {
                return found.clone();
            }
            self.seen.push(self.lines.recv_timeout(LONG).unwrap());
        }
    }

    /// Returns once every line before was read.
    fn read(&mut self) {
        let id = self.ask("initialize", &json!({"protocolVersion": 1}));
        self.answer(id);
    }

    fn open(&mut self) -> Arc<Session> {
        let id = self.ask("session/new", &json!({"cwd": "/work"}));
        self.answer(id);
        self.server().sessions().pop().unwrap()
    }

    fn prompt(&mut self, session: &Session, words: &str) -> u64 {
        let prompt = json!([{"type": "text", "text": words}]);
        let params = json!({"sessionId": session.id, "prompt": prompt});
        self.ask("session/prompt", &params)
    }

    fn stop(&mut self, session: &Session) {
        let params = json!({"sessionId": session.id});
        self.send(&json!({"method": "session/cancel", "params": params}));
        self.read();
    }

    fn close(&mut self, session: &Session) {
        let id = self.ask("session/close", &json!({"sessionId": session.id}));
        assert_eq!(self.answer(id)["result"], json!({}));
    }

    fn ended(&mut self, id: u64) -> Value {
        self.answer(id)["result"]["stopReason"].take()
    }

    fn code(&mut self, id: u64) -> Value {
        self.answer(id)["error"]["code"].take()
    }

    /// All words of the replies until now.
    fn said(&self) -> String {
        let words = |message: &Value| {
            let update = &message["params"]["update"];
            update["content"]["text"].as_str().map(str::to_owned)
        };
        self.seen.iter().filter_map(words).collect()
    }
}

impl Drop for App {
    fn drop(&mut self) {
        for go in [&*self.go, &self.slow.go, &self.played.go] {
            go.set();
        }
        self.to = None;
        let served = self.serving.take().unwrap().join();
        if !thread::panicking() {
            served.unwrap().unwrap();
        }
    }
}

/// A request that goes on until `go` is set.
fn until(go: &Arc<Latch>) -> impl Fn(&Played, &str, &Reply<'_>) -> String + Send + Sync + 'static {
    let go = Arc::clone(go);
    move |played, _, _| {
        played.begun.set();
        go.wait(LONG);
        "Done.".into()
    }
}

fn heard(id: i64) -> Arc<Announcement> {
    Arc::new(Announcement {
        id,
        at: 1.0,
        kind: "reminder".into(),
        words: format!("Reminder: tea {id}"),
    })
}

#[test]
fn busy_delivery_before_push_returns_preserves_its_pending_copy() {
    let go = Arc::<Latch>::default();
    let mut app = App::new(until(&go));
    let session = app.open();
    let running = app.prompt(&session, "go");
    app.played.begun.wait(LONG);

    app.server().announce(heard(1));
    app.slow.begun.wait(LONG);
    let busy = app.prompt(&session, "PUSHED:Reminder: te");
    assert_eq!(app.code(busy), -32003);
    app.slow.go.set();
    // The push is over once the next one begins.
    app.server().announce(heard(2));
    while session.state().notes.len() > 1 {
        thread::yield_now();
    }

    go.set();
    assert_eq!(app.ended(running), "end_turn");
    assert_eq!(app.said(), "Done.\n\nJarvis: tea 1"); // whole, as it was announced
}

#[test]
fn a_deferred_prompt_rechecks_the_session_before_reserving_a_run() {
    for closes in [false, true] {
        let go = Arc::<Latch>::default();
        let mut app = App::new(until(&go));
        let session = app.open();
        let old = app.prompt(&session, "old");
        app.played.begun.wait(LONG);
        app.stop(&session);
        let waits = app.prompt(&session, "yes");
        app.read();
        if closes {
            app.close(&session);
        } else {
            app.stop(&session);
        }
        go.set();
        assert_eq!(app.ended(old), "cancelled");
        if closes {
            assert_eq!(app.code(waits), -32602);
        } else {
            assert_eq!(app.ended(waits), "cancelled");
        }
        assert_eq!(*lock(&app.played.asked), ["old"]);
    }
}

#[test]
fn a_validation_refusal_finishing_after_close_emits_no_chunk() {
    let mut app = App::new(|_, _, _| "Seen.".into());
    let session = app.open();
    let picture = json!([{"type": "image", "mimeType": "image/png", "data": "AAAA"}]);
    let params = json!({"sessionId": session.id, "prompt": picture});
    let refused = app.ask("session/prompt", &params);
    app.played.begun.wait(LONG);
    app.close(&session);
    app.played.go.set();
    assert_eq!(app.ended(refused), "cancelled");
    assert_eq!(app.said(), "");
}

#[test]
fn a_chunk_waiting_to_write_is_dropped_after_cancel() {
    for is_draft in [false, true] {
        let mut app = App::new(move |played, _, reply| {
            played.begun.set();
            played.go.wait(LONG);
            if is_draft {
                reply.draft("late");
            } else {
                reply.note("late");
            }
            "late, too".into()
        });
        let session = app.open();
        let request = app.prompt(&session, "go");
        app.played.begun.wait(LONG);
        let server = Arc::clone(app.server());
        let writer = lock(&server.out);
        app.played.go.set();
        thread::sleep(SHORT); // it comes to the writer, and waits there
        session.run().unwrap().cancel.set();
        drop(writer);
        assert_eq!(app.ended(request), "cancelled");
        assert_eq!(app.said(), "");
    }
}

#[test]
fn a_stop_waits_neither_for_the_writer_nor_for_the_session() {
    let mut app = App::new(|played, _, reply| {
        played.begun.set();
        while !reply.is_stopped() {
            thread::yield_now();
        }
        played.go.set();
        "late".into()
    });
    let session = app.open();
    let request = app.prompt(&session, "go");
    app.played.begun.wait(LONG);
    let server = Arc::clone(app.server());
    // As while an announcement is shown to an app that does not read.
    let (state, writer) = (session.state(), lock(&server.out));
    app.send(&json!({"method": "session/cancel", "params": {"sessionId": session.id}}));
    app.played.go.wait(LONG);
    assert!(session.run().unwrap().cancel.is_set());
    drop((state, writer));
    assert_eq!(app.ended(request), "cancelled");
    assert_eq!(app.said(), "");
}

#[test]
fn a_request_that_waited_does_not_begin_after_a_stop() {
    let mut app = App::new(|_, _, _| String::new());
    let session = app.open();
    let before = session.stops();
    session.stop();
    assert!(session.begin(before).is_none());
    assert!(session.run().is_none());
    let run = session.begin(before + 1).unwrap();
    session.stop();
    assert!(run.cancel.is_set());
    session.release(&run);
    assert!(session.run().is_none());
}

#[test]
fn nothing_is_written_of_a_session_after_it_was_closed() {
    let mut app = App::new(|_, _, _| String::new());
    let session = app.open();
    let server = Arc::clone(app.server());
    assert!(server.say(&session, None, "agent_message_chunk", "open"));
    app.close(&session);
    assert!(!server.say(&session, None, "agent_message_chunk", "closed"));
    app.read();
    assert_eq!(app.said(), "open");
}

#[test]
fn a_worker_flushing_announcements_does_not_hold_off_cancel() {
    let mut app = App::new(|_, _, _| "Done.".into());
    let session = app.open();
    for id in [1, 2] {
        session.state().keep(Note::Heard(heard(id)));
    }
    app.read();
    let server = Arc::clone(app.server());
    let writer = lock(&server.out);
    let request = app.prompt(&session, "go");
    thread::sleep(SHORT); // it comes to the writer with the first of them
    let run = session.run().unwrap(); // which needs the lock of the session's state for a moment
    assert_eq!(session.state().notes.len(), 2);
    run.cancel.set();
    drop(writer);
    assert_eq!(app.ended(request), "cancelled");
    assert_eq!(app.said(), "");
    assert_eq!(session.state().notes.len(), 2);
}

#[test]
fn a_pushed_line_is_written_whole_before_a_prompt_starts_answering() {
    let mut app = App::held("tea", |_, _, _| "Done.".into());
    let session = app.open();
    let shown = app.prompt(&session, "PUSHED:Reminder: tea");
    app.begun.wait(LONG);
    let later = app.prompt(&session, "question");
    thread::sleep(SHORT);
    assert!(lock(&app.played.asked).is_empty());
    app.go.set();
    assert_eq!(app.ended(shown), "end_turn");
    assert_eq!(app.ended(later), "end_turn");
    assert_eq!(app.said(), "Reminder: teaDone.");
}

#[test]
fn a_prompt_typed_right_after_clear_runs_on_the_cleared_session() {
    let go = Arc::<Latch>::default();
    let ends = Arc::clone(&go);
    let mut app = App::new(move |played, words, _| {
        if words == "work" {
            ends.wait(LONG);
        }
        lock(&played.forgotten).to_string()
    });
    let session = app.open();
    let first = app.prompt(&session, "work");
    while lock(&app.played.asked).is_empty() {
        thread::yield_now();
    }
    app.stop(&session);
    let cleared = app.prompt(&session, "/clear");
    let next = app.prompt(&session, "next");
    app.read();
    go.set();
    app.played.begun.wait(LONG);
    thread::sleep(SHORT); // the prompt would begin now
    assert_eq!(*lock(&app.played.asked), ["work"]);
    app.played.go.set();
    assert_eq!(app.ended(first), "cancelled");
    assert_eq!(app.ended(cleared), "end_turn");
    assert_eq!(app.ended(next), "end_turn");
    assert!(app.said().ends_with('1'), "{}", app.said());
}

#[test]
fn three_prompts_wait_for_a_stopped_request_and_the_next_is_refused_at_once() {
    let go = Arc::<Latch>::default();
    let mut app = App::new(until(&go));
    let session = app.open();
    app.prompt(&session, "work");
    app.played.begun.wait(LONG);
    app.stop(&session);
    for _ in 0..3 {
        app.prompt(&session, "next");
    }
    let more = app.prompt(&session, "one too many");
    app.read();
    assert_eq!(session.state().waiting, 3);
    assert_eq!(app.code(more), -32003);
    go.set();
}

#[test]
fn a_clear_waits_for_the_one_before_it() {
    let go = Arc::<Latch>::default();
    let mut app = App::new(until(&go));
    app.played.go.set();
    let session = app.open();
    let first = app.prompt(&session, "work");
    app.played.begun.wait(LONG);
    app.stop(&session);
    let before = Arc::<Latch>::default();
    session.state().clearing = Some(Arc::clone(&before));
    let cleared = app.prompt(&session, "/clear");
    app.read();
    go.set();
    assert_eq!(app.ended(first), "cancelled");
    thread::sleep(SHORT);
    assert_eq!(*lock(&app.played.forgotten), 0);
    before.set();
    assert_eq!(app.ended(cleared), "end_turn");
    assert_eq!(*lock(&app.played.forgotten), 1);
}

#[test]
fn a_request_ends_once_nobody_reads_its_reply() {
    let stopped = Arc::<Latch>::default();
    let ends = Arc::clone(&stopped);
    let mut app = App::new(move |played, _, reply| {
        played.begun.set();
        played.go.wait(LONG);
        reply.draft("One");
        if reply.is_stopped() {
            ends.set();
        }
        String::new()
    });
    let session = app.open();
    app.prompt(&session, "go");
    app.played.begun.wait(LONG);
    app.lines = mpsc::channel().1; // the app has gone
    app.played.go.set();
    stopped.wait(LONG);
    assert!(stopped.is_set());
}

#[test]
fn an_agent_that_panics_fails_its_request_alone() {
    let mut app = App::new(|_, words, _| {
        assert_eq!(words, "fine", "private words");
        "Fine.".into()
    });
    let session = app.open();
    let failed = app.prompt(&session, "broken");
    let error = app.answer(failed)["error"].clone();
    assert_eq!(
        error,
        json!({"code": -32603, "message": "Jarvis failed: panic"})
    );
    let fine = app.prompt(&session, "fine");
    assert_eq!(app.ended(fine), "end_turn");
}
