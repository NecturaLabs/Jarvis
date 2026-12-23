//! A request's life, with the test in the place of the Python server.

use rusqlite::Connection;
use tokio::{
    io::{AsyncBufReadExt as _, AsyncWriteExt as _, BufReader},
    net::UnixStream,
    sync::mpsc,
};

use super::*;
use crate::{
    runs::files::Scratch,
    store::{Db, access::Access, usage::Usage},
};

const CHAT: &str = "cccccccccccccccccccccccccccccccc";
const OTHER: &str = "dddddddddddddddddddddddddddddddd";
const SOON: Duration = Duration::from_secs(20);

/// The tables that a request's life reads, of two accounts that may use the service.
const ACCOUNTS: &str = "
    CREATE TABLE email_access (email, permitted, owner);
    CREATE TABLE discord_access (principal, owner);
    CREATE TABLE email_account (email, provider, principal, profile, name, avatar, last_seen_at);
    CREATE TABLE email_session (token, principal, expires);
    CREATE TABLE session_browser (token, seen);
    CREATE TABLE session_cookie (token, until);
    CREATE TABLE approved_profile (profile);
    INSERT INTO approved_profile VALUES ('one'), ('two');
    INSERT INTO email_access VALUES ('1', 1, 1), ('2', 1, 0);
    INSERT INTO email_account VALUES ('1', 'google', '1', 'one', '', '', 9000000000),
        ('2', 'google', '2', 'two', '', '', 9000000000);
    INSERT INTO email_session VALUES ('browser', '1', 9000000000);
    INSERT INTO session_browser VALUES ('browser', 9000000000);";
const USAGE: &str =
    "CREATE TABLE account (profile, tier, paused, five_start, five_used, week_anchor,
    week_start, week_used, upload_start, upload_used, download_start, download_used);";

/// The service's state, which outlives the servers over it.
struct State(Scratch);

/// One start of the program, and what it asks the Python server for.
struct Serves {
    life: Arc<Life>,
    asks: mpsc::UnboundedReceiver<UnixStream>,
    python: tokio::task::JoinHandle<()>,
}

/// The Python server's end of one piece of work.
struct Worker {
    asked: Value,
    lines: BufReader<UnixStream>,
}

impl State {
    fn new() -> Self {
        let state = Self(Scratch::new());
        for (name, tables) in [("access", ACCOUNTS), ("usage", USAGE)] {
            let db = Connection::open(state.0.0.join(name)).unwrap();
            db.pragma_update(None, "journal_mode", "WAL").unwrap();
            db.execute_batch(tables).unwrap();
        }
        for profile in ["one", "two"] {
            super::super::files::make(&state.0.0.join("profiles").join(profile)).unwrap();
        }
        state
    }

    fn serve(&self) -> Serves {
        let db = |name| Db::new(self.0.0.join(name), Duration::from_secs(5));
        let tier = json!({"five_hours": null, "week": null});
        let limits = json!({
            "t1": tier, "t2": tier, "t3": tier, "upload_bytes_per_hour": 1,
            "download_bytes_per_hour": 1, "warn_at": 1.0, "reply_tokens": 1, "cached_weight": 1.0,
        });
        let patterns: crate::words::Written =
            serde_json::from_value(json!({"email": "", "discord_id": ""})).unwrap();
        let stores = Stores {
            access: Arc::new(Access {
                db: db("access"),
                patterns: patterns.try_into().unwrap(),
            }),
            chats: Arc::new(Files::new(self.0.0.join("profiles"))),
            usage: Arc::new(Usage {
                db: db("usage"),
                limits: serde_json::from_value(limits).unwrap(),
            }),
            maintenance: self.0.0.join("maintenance"),
        };
        let (ours, theirs) = Link::pair();
        let link = Arc::new(ours);
        let listens = Arc::clone(&link);
        tokio::spawn(async move { listens.listen(drop).await });
        let (asked, asks) = mpsc::unbounded_channel();
        let python = tokio::spawn(async move {
            theirs
                .listen(|(_, socket)| asked.send(socket).unwrap())
                .await;
        });
        Serves {
            life: Life::new(link, stores, 1),
            asks,
            python,
        }
    }

    /// The files that are kept to go on with a request.
    fn kept(&self, profile: &str) -> Vec<String> {
        let folder = std::fs::read_dir(run::folder(&self.0.0, profile));
        let mut names: Vec<_> = folder
            .into_iter()
            .flatten()
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .collect();
        names.sort();
        names
    }
}

fn message(profile: &str, request: &str, chat: &str) -> Send {
    Send {
        profile: profile.to_owned(),
        session: "browser".to_owned(),
        request: request.to_owned(),
        chat: chat.to_owned(),
        words: format!("Words of {request}"),
        web_owner: profile == "one",
        ..Send::default()
    }
}

fn waiting(words: &str) -> Queued {
    Queued {
        session: "browser".to_owned(),
        ..Queued::new(words.to_owned()).unwrap()
    }
}

impl Serves {
    async fn start(&self, send: Send) -> Arc<Run> {
        let started = self.life.start(send).await;
        let Ok((run, _)) = started else {
            panic!("it starts");
        };
        run
    }

    /// The next piece of work, as the Python server is asked for it.
    async fn work(&mut self) -> Worker {
        let socket = timeout(SOON, self.asks.recv()).await.unwrap().unwrap();
        let mut worker = Worker {
            asked: Value::Null,
            lines: BufReader::new(socket),
        };
        worker.asked = worker.hear().await;
        worker
    }

    async fn is_free(&self, profile: &str) {
        let life = &self.life;
        let free = async {
            while life.line.holds(profile) || lock(&life.runs).contains_key(profile) {
                sleep(Duration::from_millis(2)).await;
            }
            // Its files go last.
            let mut under_way = life.under_way.subscribe();
            under_way.wait_for(|count| *count == 0).await.unwrap();
        };
        timeout(SOON, free)
            .await
            .expect("the account is free again");
    }

    fn asks_for_nothing(&mut self) {
        assert!(self.asks.try_recv().is_err(), "nothing else is done");
    }
}

impl Worker {
    async fn hear(&mut self) -> Value {
        let mut line = String::new();
        let read = timeout(SOON, self.lines.read_line(&mut line));
        assert!(read.await.unwrap().unwrap() > 0, "the program ended");
        serde_json::from_str(&line).unwrap()
    }

    async fn say(&mut self, said: Value) {
        let line = said.to_string() + "\n";
        self.lines.write_all(line.as_bytes()).await.unwrap();
    }

    /// Says how the reply ended, and that nothing more comes.
    async fn ends(mut self, kind: &str) {
        self.say(json!({"say": "leaves"})).await;
        self.say(json!({"say": "ending"})).await;
        self.say(json!({"say": "event", "kind": kind, "values": {}}))
            .await;
        self.say(json!({"say": "over", "timings": null, "failed": ""}))
            .await;
        self.say(json!({"say": "end"})).await;
        // It is closed by the program, once that has read all of it.
        while timeout(SOON, self.lines.read_line(&mut String::new()))
            .await
            .unwrap()
            .is_ok_and(|read| read > 0)
        {}
    }

    async fn answers(&mut self, value: Value) {
        self.say(json!({"say": "answer", "value": value})).await;
    }

    async fn keeps(&mut self) {
        self.say(json!({"say": "checkpoint", "at": 1, "state": {"elapsed_s": 7.0}}))
            .await;
        assert_eq!(self.hear().await["say"], "kept");
    }

    fn words(&self) -> &str {
        self.asked["words"].as_str().unwrap()
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_request_is_kept_while_it_runs_and_the_next_one_follows() {
    let state = State::new();
    let mut now = state.serve();
    let run = now.start(message("one", "1", CHAT)).await;
    now.life
        .queues
        .add("one", CHAT, waiting("Next"), Place::Last)
        .unwrap();
    let mut worker = now.work().await;
    assert_eq!(
        (&worker.asked["do"], worker.words()),
        (&json!("reply"), "Words of 1")
    );
    worker.keeps().await;
    let kept = std::fs::read(run::folder(&state.0.0, "one").join(format!("{CHAT}.1.json")));
    let kept: Value = serde_json::from_slice(&kept.unwrap()).unwrap();
    assert_eq!(kept["checkpoint"]["elapsed_s"], 7.0);
    let busy = now.life.start(message("one", "2", OTHER)).await;
    assert!(matches!(
        busy,
        Err(NotStarted::Refused(Refused::Elsewhere(_)))
    ));
    worker.ends("done").await;
    assert_eq!(run.ended().0, Some("done"));
    let next = now.work().await;
    assert_eq!(next.words(), "Next");
    next.ends("done").await;
    now.is_free("one").await;
    assert_eq!(state.kept("one"), [""; 0]);
    now.asks_for_nothing();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_message_whose_worker_dies_waits_first_and_is_held() {
    let state = State::new();
    let mut now = state.serve();
    let queues = &now.life.queues;
    for words in ["First", "Second"] {
        queues
            .add("one", CHAT, waiting(words), Place::Last)
            .unwrap();
    }
    let run = now.life.start_next("one", None).await.unwrap();
    drop(now.work().await);
    now.is_free("one").await;
    assert_eq!(run.ended().0, Some("error"));
    let queue = now.life.queues.view("one", CHAT);
    let texts: Vec<_> = queue["items"].as_array().unwrap().iter().collect();
    assert_eq!(
        (&texts[0]["text"], &texts[1]["text"], &queue["held"]),
        (&json!("First"), &json!("Second"), &json!(true))
    );
    assert_eq!(state.kept("one"), [""; 0]);
    now.asks_for_nothing();
}

/// What a start goes on with, by its words, and that it asked first what is left of each.
async fn goes_on(now: &mut Serves, many: usize) -> Vec<String> {
    tokio::spawn(Arc::clone(&now.life).resume());
    let mut words = Vec::new();
    for _ in 0..2 * many {
        let mut worker = now.work().await;
        if worker.asked["do"] == "recover" {
            let file = std::fs::read(worker.asked["file"].as_str().unwrap()).unwrap();
            worker.answers(serde_json::from_slice(&file).unwrap()).await;
            continue;
        }
        assert_eq!(worker.asked["goes_on"], true);
        words.push(worker.asked["meta"]["display"].as_str().unwrap().to_owned());
        worker.ends("done").await;
    }
    for profile in ["one", "two"] {
        now.is_free(profile).await;
    }
    words.sort();
    words
}

#[tokio::test(flavor = "multi_thread")]
async fn what_a_restart_sets_aside_goes_on_once() {
    let state = State::new();
    let mut first = state.serve();
    first.start(message("one", "1", CHAT)).await;
    let mut worker = first.work().await;
    worker.keeps().await;
    first.start(message("two", "2", CHAT)).await; // it waits in the line
    let life = Arc::clone(&first.life);
    let drained = tokio::spawn(async move { life.drain().await });
    let told = worker.hear().await;
    assert_eq!(
        (&told["say"], &told["cut"], &told["asked"]),
        (&json!("stop"), &json!(true), &json!(false))
    );
    worker.ends("stopped").await;
    assert_eq!(timeout(SOON, drained).await.unwrap().unwrap(), 2);
    first.asks_for_nothing();
    let late = first.life.start(message("one", "3", CHAT)).await;
    assert!(matches!(late, Err(NotStarted::Refused(Refused::Draining))));
    let is_kept = |name: &String| name.ends_with(".json");
    for profile in ["one", "two"] {
        assert_eq!(state.kept(profile).iter().filter(|n| is_kept(n)).count(), 1);
    }

    let mut second = state.serve();
    assert_eq!(goes_on(&mut second, 2).await, ["Words of 1", "Words of 2"]);
    second.asks_for_nothing();
    assert_eq!(state.kept("one"), [""; 0]);
    assert_eq!(state.kept("two"), [""; 0]);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_request_goes_on_after_the_python_server_is_gone() {
    let state = State::new();
    let mut first = state.serve();
    let run = first.start(message("one", "1", CHAT)).await;
    let worker = first.work().await;
    first.python.abort();
    drop(worker);
    first.is_free("one").await;
    assert_eq!(run.ended().0, None, "no page is told that it failed");
    let mut second = state.serve();
    assert_eq!(goes_on(&mut second, 1).await, ["Words of 1"]);
    second.asks_for_nothing();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_request_that_has_its_reply_or_is_given_up_is_not_done_again() {
    for left in [json!(CHAT), Value::Null] {
        let state = State::new();
        let mut first = state.serve();
        first.start(message("one", "1", CHAT)).await;
        let worker = first.work().await;
        first.python.abort();
        drop(worker);
        first.is_free("one").await;
        let mut second = state.serve();
        tokio::spawn(Arc::clone(&second.life).resume());
        let mut worker = second.work().await;
        assert_eq!(worker.asked["do"], "recover");
        worker.answers(left).await;
        second.is_free("one").await;
        assert_eq!(state.kept("one"), [""; 0]);
        second.asks_for_nothing();
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_request_that_is_stopped_before_it_goes_on_is_kept_with_what_it_did() {
    let state = State::new();
    let mut first = state.serve();
    first.start(message("one", "1", CHAT)).await;
    let worker = first.work().await;
    first.python.abort();
    drop(worker);
    first.is_free("one").await;
    let mut second = state.serve();
    tokio::spawn(Arc::clone(&second.life).resume());
    let mut worker = second.work().await;
    assert!(second.life.stop("one", "1", "", Manner::default()));
    let file = std::fs::read(worker.asked["file"].as_str().unwrap()).unwrap();
    worker.answers(serde_json::from_slice(&file).unwrap()).await;
    let mut keeps = second.work().await;
    assert_eq!(
        (&keeps.asked["do"], &keeps.asked["goes_on"]),
        (&json!("keep"), &json!(true))
    );
    keeps.answers(json!(true)).await;
    second.is_free("one").await;
    assert_eq!(state.kept("one"), [""; 0]);
    second.asks_for_nothing();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_message_replaced_in_the_line_is_kept_before_the_next_one_starts() {
    let state = State::new();
    let mut now = state.serve();
    now.start(message("two", "1", CHAT)).await;
    let holds = now.work().await;
    let run = now.start(message("one", "2", CHAT)).await;
    now.life
        .queues
        .add("one", CHAT, waiting("Instead"), Place::First)
        .unwrap();
    let how = Manner {
        replaces: true,
        ..Manner::default()
    };
    assert!(now.life.stop("one", "2", "", how));
    let mut keeps = now.work().await;
    assert_eq!(
        (&keeps.asked["do"], &keeps.asked["replaced"]),
        (&json!("keep"), &json!(true))
    );
    assert!(now.life.start_next("one", None).await.is_none());
    keeps.answers(json!(true)).await;
    holds.ends("done").await;
    let next = now.work().await;
    assert_eq!(next.words(), "Instead");
    assert_eq!(run.ended().0, Some("stopped"));
    next.ends("done").await;
    now.is_free("one").await;
    now.asks_for_nothing();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_stop_that_came_first_holds_after_a_restart_too() {
    let state = State::new();
    let first = state.serve();
    assert!(!first.life.stop("one", "1", "", Manner::default()));
    let mut second = state.serve();
    let late = second.life.start(message("one", "1", CHAT)).await;
    assert!(matches!(late, Err(NotStarted::Refused(Refused::Stopped))));
    second.start(message("one", "2", CHAT)).await;
    second.work().await.ends("done").await;
    second.is_free("one").await;
    second.asks_for_nothing();
}
