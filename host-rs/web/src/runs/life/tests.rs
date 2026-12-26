//! A request's life, with the test in the place of the Python server.

use jarvis_engine::agent::woken;
use jarvis_model::stand::{Does, Stand};
use rusqlite::Connection;
use tokio::{
    io::{AsyncBufReadExt as _, AsyncWriteExt as _, BufReader},
    net::UnixStream,
    sync::mpsc,
};

use super::{super::queue::Place, *};
use crate::{
    runs::{files::Scratch, turn::tests::engine_line},
    store::{Db, access::Access, nanos, usage::Usage},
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
const USAGE: &str = "CREATE TABLE account (profile UNIQUE, tier, paused DEFAULT 0, five_start,
    five_used DEFAULT 0, week_anchor, week_start, week_used DEFAULT 0, upload_start,
    upload_used DEFAULT 0, download_start, download_used DEFAULT 0);
    CREATE TABLE call (at, profile, device, channel, prompt, completion, cached, counted);
    CREATE TABLE transfer (at, profile, direction, bytes, source);";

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
        self.serve_to(false)
    }

    /// Serves a site with accounts, or the one of this computer alone, which has none.
    fn serve_to(&self, is_local: bool) -> Serves {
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
                is_local,
                db: db("access"),
                patterns: patterns.try_into().unwrap(),
            }),
            chats: Arc::new(Files::new(self.0.0.join("profiles"))),
            usage: Arc::new(Usage {
                db: db("usage"),
                limits: serde_json::from_value(limits).unwrap(),
                actor: "",
            }),
            maintenance: self.0.0.join("maintenance"),
        };
        let (ours, theirs) = Link::pair();
        let link = Arc::new(ours);
        let listens = Arc::clone(&link);
        tokio::spawn(async move { listens.listen().await });
        let (asked, asks) = mpsc::unbounded_channel();
        let python = tokio::spawn(async move {
            theirs
                .questions(|(_, socket)| asked.send(socket).unwrap())
                .await;
        });
        Serves {
            life: Life::new(link, stores, 1, crate::runs::turn::unasked()),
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
    async fn ends(self, kind: &str) {
        self.ends_with(kind, json!({"spent": [0, 0, 0], "written": 0}))
            .await;
    }

    async fn ends_with(mut self, kind: &str, cost: Value) {
        self.say(json!({"say": "leaves"})).await;
        self.say(json!({"say": "ending"})).await;
        self.say(json!({"say": "event", "kind": kind, "values": {}}))
            .await;
        let mut over = json!({"say": "over", "timings": null, "failed": ""});
        over.as_object_mut()
            .unwrap()
            .extend(cost.as_object().unwrap().clone());
        self.say(over).await;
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

/// What the Python server has for every request. The engine is a program that only fails.
fn server_of(root: &Path) -> Value {
    json!({
        "is_usable": true,
        "engine": {"command": [["/bin/false"], true]},
        "tools": {"command": ["/bin/false"]},
        "modules": root,
        "model": {
            "address": "http://127.0.0.1:9/v1", "key": "", "patience_s": 1.0, "connect_s": 1.0,
            "is_remote": false, "certificates": "/nonexistent",
        },
        "served": {
            "name": "model", "temperature": null, "thinking_temperature": null, "logit_bias": {},
            "efforts": {}, "patience_s": 1.0,
        },
        "shown": {"private": [], "receipt_label": "Done", "receipt": "^$"},
        "chat": {}, "coding": {}, "shell_s": 60, "setup": {}, "log_level": "INFO",
        "folders": [root, root, root, root],
        "filters": root.join("filters"),
    })
}

/// The part of a request that is done here, when the model reads no picture (any more).
#[tokio::test(flavor = "multi_thread")]
async fn a_picture_that_cannot_be_read_is_answered_in_words_and_the_chat_goes_on() {
    let state = State::new();
    let root = &state.0.0;
    let mut now = state.serve();
    let run = now.start(message("one", "1", CHAT)).await;
    let queues = &now.life.queues;
    queues
        .add("one", CHAT, waiting("Next"), Place::Last)
        .unwrap();
    let mut worker = now.work().await;
    let asked = json!({
        "profile": root.join("profiles/one"), "workspace": root.join("workspaces/one"),
        "request": "1", "logged": "", "account": "", "session": "20261222-101500-aaaaaa",
        "words": worker.words(), "history": [], "summary": null,
        "pictures": [{"name": "image", "mime": "image/png", "data": "eA=="}],
        "effort": "", "sees": false, "window": null, "resume": null, "goes_on": false,
        "web_state": "", "sites": [], "is_owner": false, "watches": false, "todos": [],
    });
    worker
        .say(json!({"say": "engine", "asked": asked, "server": server_of(root)}))
        .await;
    // The first that the chat hears is a whole reply, which it keeps like any other. Nothing was read,
    // so there is no work to remember.
    let said = worker.hear().await;
    let words = TEXTS.at("request").at("unread_pictures").words();
    assert_eq!(
        (&said["say"], &said["end"]),
        (&json!("ended"), &json!("reply"))
    );
    assert_eq!(said["text"], words);
    assert_eq!(
        (&said["memory"], &said["summary"]),
        (&Value::Null, &Value::Null)
    );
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
async fn what_a_request_used_is_counted_however_it_ends() {
    let state = State::new();
    let mut now = state.serve();
    now.start(message("two", "1", CHAT)).await;
    let cost = json!({"spent": [100, 20, 30], "written": 7});
    now.work().await.ends_with("stopped", cost).await;
    now.is_free("two").await;
    let life = Arc::clone(&now.life);
    let asked = tokio::spawn(async move { life.compact("two", "browser", CHAT, "").await });
    let mut worker = now.work().await;
    let answer = json!({"status": 200, "body": {}, "spent": [5, 1, 0], "written": 0});
    worker.answers(answer).await;
    let (status, _) = asked.await.unwrap().unwrap().unwrap_or_default();
    assert_eq!(status, 200);
    let used = now.life.usage.of("two", || Ok(false)).unwrap();
    assert_eq!(used["five_hours"]["used"], 126);
    assert_eq!(
        used["upload"]["used"], 7,
        "more than the limit, as it is written"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn what_the_model_did_is_counted_when_the_worker_is_lost() {
    let state = State::new();
    std::fs::create_dir_all(state.0.0.join("profiles/two/state/jarvis")).unwrap();
    std::fs::create_dir_all(state.0.0.join("workspaces/two")).unwrap();
    let answer = json!({
        "choices": [{"delta": {"content": "At noon."}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 3},
    });
    let answer = format!("data: {answer}\n\ndata: [DONE]\n\n");
    let model = Stand::new([Does::Says(200, answer)], 1 << 20).await;
    let asks = json!({
        "request": "1", "type": "model_call", "id": "m1", "body": {"stream": true, "messages": []},
    });
    let script = format!("read -r l; read -r l; echo '{asks}'; cat > /dev/null");
    let mut line = engine_line(&state.0.0, "two", "1", Some(&script));
    line["server"]["model"]["address"] = model.address().into();
    line["server"]["model"]["key"] = "k".into();
    let ready = json!({"ready": {"prompt": "You are Jarvis.", "tools": []}});
    let tools = format!("read -r l; echo '{ready}'; cat > /dev/null");
    line["server"]["tools"]["command"] = json!(["/bin/sh", "-c", tools]);

    let mut now = state.serve();
    let run = now.start(message("two", "1", CHAT)).await;
    let mut worker = now.work().await;
    worker.say(line).await;
    let kept = worker.hear().await;
    assert_eq!(kept["kind"], "checkpoint", "{kept}");
    let kept = json!({"say": "checkpoint", "at": 1, "state": kept["value"]});
    worker.say(kept).await;
    assert_eq!(worker.hear().await["say"], "kept");
    worker.say(json!({"say": "took"})).await;
    let spent = loop {
        let said = worker.hear().await;
        if said["say"] != "here" {
            break said;
        }
    };
    assert_eq!(spent["value"], json!([9, 3, 0]), "{spent}");
    drop(worker);
    now.is_free("two").await;
    assert_eq!(run.ended().0, Some("error"));
    let used = now.life.usage.of("two", || Ok(false)).unwrap();
    assert_eq!(used["five_hours"]["used"], 12);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_page_is_told_its_place_in_the_line_first() {
    let state = State::new();
    let mut now = state.serve();
    now.start(message("one", "1", CHAT)).await;
    let first = now.work().await;
    let Ok((_, page)) = now.life.start(message("two", "2", CHAT)).await else {
        panic!("it starts");
    };
    let mut told = page.stream(false, || std::future::ready(Some(true)), ());
    let said = timeout(SOON, told.recv()).await.unwrap().unwrap();
    let said: Value = serde_json::from_slice(&said).unwrap();
    assert_eq!(said, json!({"type": "queued", "seq": 1, "place": 1}));
    first.ends("done").await;
    now.work().await.ends("done").await;
    now.is_free("two").await;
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
    let cut = now.life.reserve().await;
    tokio::spawn(Arc::clone(&now.life).resume(cut));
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
    let queues = &first.life.queues;
    let item = waiting("Waits");
    queues.add("one", OTHER, item, Place::Last).unwrap();
    queues.hold("one", OTHER, true);
    let late = first.life.start(message("one", "3", OTHER)).await;
    assert!(matches!(late, Err(NotStarted::Refused(Refused::Draining))));
    // What is refused lets no queue go.
    assert_eq!(queues.view("one", OTHER)["held"], true);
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
        let cut = second.life.reserve().await;
        tokio::spawn(Arc::clone(&second.life).resume(cut));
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
    let cut = second.life.reserve().await;
    tokio::spawn(Arc::clone(&second.life).resume(cut));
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

/// The words that wait in a chat, as a server that starts now finds them.
fn found(state: &State, profile: &str) -> Vec<String> {
    let view = Queues::new(state.0.0.clone()).view(profile, CHAT);
    let items = view["items"].as_array().unwrap().iter();
    items
        .map(|item| item["text"].as_str().unwrap().to_owned())
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn a_cut_request_goes_on_before_a_new_message() {
    let state = State::new();
    let mut first = state.serve();
    first.start(message("one", "1", CHAT)).await;
    let worker = first.work().await;
    first.python.abort();
    drop(worker);
    first.is_free("one").await;
    let mut second = state.serve();
    let cut = second.life.reserve().await;
    let new = second.life.start(message("one", "2", CHAT)).await;
    assert!(matches!(new, Err(NotStarted::Refused(Refused::Busy))));
    // Another program has the account's folder for a moment longer.
    let other = lease(&run::folder(second.life.root(), "one")).unwrap();
    tokio::spawn(Arc::clone(&second.life).resume(cut));
    sleep(AGAIN / 2).await;
    second.asks_for_nothing();
    drop(other);
    assert_eq!(second.work().await.asked["do"], "recover");
}

#[test]
fn an_account_is_free_at_once_when_its_lease_ends() {
    let folder = tempfile::tempdir().unwrap();
    let held = lease(folder.path()).unwrap();
    // A program that is just being started has every open file too, until it runs.
    let shared = held.0.try_clone().unwrap();
    assert_eq!(
        lease(folder.path()).unwrap_err().kind(),
        io::ErrorKind::WouldBlock
    );
    drop(held);
    assert!(lease(folder.path()).is_ok());
    drop(shared);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_cut_request_waits_for_another_program_however_long_that_has_the_account() {
    let state = State::new();
    let mut first = state.serve();
    first.start(message("one", "1", CHAT)).await;
    let worker = first.work().await;
    first.python.abort();
    drop(worker);
    first.is_free("one").await;
    let second = state.serve();
    let cut = second.life.reserve().await.remove(0);
    let _other = lease(&run::folder(second.life.root(), "one")).unwrap();
    let went = second
        .life
        .resume_one(cut.place.unwrap(), "one", &cut.files[0]);
    // Only what fails is given up after a number of tries.
    assert!(matches!(went.await, Err(NotYet::Refused(Refused::Busy))));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_page_that_comes_back_at_once_waits_for_the_cut_request() {
    let state = State::new();
    let mut first = state.serve();
    first.start(message("one", "1", CHAT)).await;
    let worker = first.work().await;
    first.python.abort();
    drop(worker);
    first.is_free("one").await;
    let mut second = state.serve();
    let cut = second.life.reserve().await;
    let life = Arc::clone(&second.life);
    let comes = tokio::spawn(async move { life.expected("one", CHAT).await });
    assert!(second.life.expected("one", "another").await.is_none());
    sleep(AGAIN / 2).await;
    assert!(!comes.is_finished());
    tokio::spawn(Arc::clone(&second.life).resume(cut));
    let mut worker = second.work().await;
    let file = std::fs::read(worker.asked["file"].as_str().unwrap()).unwrap();
    worker.answers(serde_json::from_slice(&file).unwrap()).await;
    let run = comes.await.unwrap();
    assert_eq!(run.expect("it goes on").request, "1");
}

#[tokio::test(flavor = "multi_thread")]
async fn no_page_hears_that_a_cut_request_was_stopped() {
    let state = State::new();
    let mut first = state.serve();
    let one = first.start(message("one", "1", CHAT)).await;
    let mut worker = first.work().await;
    let two = first.start(message("two", "2", CHAT)).await; // it waits in the line
    assert!(!first.life.is_stopping());
    assert_eq!(first.life.line.drain().len(), 2); // before their runs are set aside
    assert!(first.life.is_stopping(), "a page is told to ask again");
    assert_eq!(worker.hear().await["cut"], true);
    worker.ends("stopped").await;
    for (profile, run) in [("one", one), ("two", two)] {
        first.is_free(profile).await;
        assert_eq!(run.ended().0, None);
        assert!(!state.kept(profile).is_empty(), "it goes on later");
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_crash_loses_no_words_on_their_way() {
    let state = State::new();
    let mut first = state.serve();
    let run = first.start(message("one", "1", CHAT)).await;
    let mut worker = first.work().await;
    for words in ["Added", "Later"] {
        assert!(first.life.adds(&run, &waiting(words)));
    }
    assert_eq!(found(&state, "one"), ["Added", "Later"]);
    worker.say(json!({"say": "reads"})).await;
    for _ in 0..2 {
        assert_eq!(worker.hear().await["say"], "steer");
    }
    let took = json!({"say": "event", "kind": "steered", "values": {"count": 1}});
    worker.say(took).await;
    worker.keeps().await;
    assert_eq!(found(&state, "one"), ["Later"]); // the checkpoint has the other
    worker.ends("done").await;
    let next = first.work().await;
    assert_eq!(next.words(), "Later");
    assert_eq!(found(&state, "one"), [""; 0]); // its own file has it

    let queues = &first.life.queues;
    let item = waiting("Taken");
    queues.add("two", CHAT, item.clone(), Place::Last).unwrap();
    assert_eq!(queues.take("two", CHAT, &item.id).unwrap().text, "Taken");
    assert_eq!(found(&state, "two"), ["Taken"]);
    queues.drop_session("two", "browser");
    assert_eq!(found(&state, "two"), [""; 0]);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_message_of_the_queue_is_in_one_place_after_a_crash_and_goes_back_when_it_fails() {
    let state = State::new();
    let mut first = state.serve();
    let item = waiting("Queued");
    let queues = &first.life.queues;
    queues.add("one", CHAT, item.clone(), Place::Last).unwrap();
    assert!(first.life.start_next("one", None).await.is_some());
    let worker = first.work().await;
    first.python.abort();
    drop(worker);
    first.is_free("one").await;
    // As when it crashed between the two files.
    Queues::new(state.0.0.clone())
        .add("one", CHAT, item, Place::Last)
        .unwrap();

    let mut second = state.serve();
    let cut = second.life.reserve().await;
    assert_eq!(second.life.queues.view("one", CHAT)["items"], json!([]));
    tokio::spawn(Arc::clone(&second.life).resume(cut));
    let mut worker = second.work().await;
    let file = std::fs::read(worker.asked["file"].as_str().unwrap()).unwrap();
    let mut meta: Value = serde_json::from_slice(&file).unwrap();
    meta.as_object_mut().unwrap().remove("queued"); // the Python server reads past it
    worker.answers(meta).await;
    let worker = second.work().await;
    assert_eq!(worker.words(), "Queued");
    worker.ends("error").await;
    second.is_free("one").await;
    assert_eq!(found(&state, "one"), ["Queued"]);
    assert_eq!(second.life.queues.view("one", CHAT)["held"], true);
}

/// The program crashes after it saved where to go on, or once the reply was saved, and before it let go
/// of the words that are in there.
#[tokio::test(flavor = "multi_thread")]
async fn added_words_that_a_request_has_are_not_sent_again_after_a_crash() {
    for is_over in [false, true] {
        let state = State::new();
        let mut first = state.serve();
        let run = first.start(message("one", "1", CHAT)).await;
        let mut worker = first.work().await;
        let items = ["First", "Second", "Third"].map(waiting);
        for item in &items {
            assert!(first.life.adds(&run, item));
        }
        worker.say(json!({"say": "reads"})).await;
        for _ in &items {
            worker.hear().await;
        }
        let took = |count| json!({"say": "event", "kind": "steered", "values": {"count": count}});
        worker.say(took(1)).await;
        worker.keeps().await;
        worker.say(took(2)).await;
        worker
            .say(json!({"say": "event", "kind": "text", "values": {}}))
            .await;
        timeout(SOON, async {
            while run.ended().1 < 3 {
                sleep(Duration::from_millis(2)).await;
            }
        })
        .await
        .unwrap();
        first.python.abort();
        drop(worker);
        first.is_free("one").await;
        let queue = state.0.0.join("queues/one.json");
        std::fs::remove_file(queue).unwrap();
        let before = Queues::new(state.0.0.clone());
        for item in items {
            before.add("one", CHAT, item, Place::Last).unwrap();
        }

        let mut second = state.serve();
        let cut = second.life.reserve().await;
        assert_eq!(found(&state, "one"), ["Second", "Third"]);
        tokio::spawn(Arc::clone(&second.life).resume(cut));
        let mut worker = second.work().await;
        let left = if is_over { json!(CHAT) } else { json!(null) };
        worker.answers(left).await;
        second.is_free("one").await;
        let left: &[&str] = if is_over {
            &["Third"]
        } else {
            &["Second", "Third"]
        };
        assert_eq!(found(&state, "one"), left);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_message_is_back_in_the_queue_before_its_own_file_goes() {
    let state = State::new();
    let mut now = state.serve();
    // More than a pipe holds, so that who writes it waits until all of it is read.
    let item = waiting(&"é".repeat(15_000));
    let queues = &now.life.queues;
    queues.add("one", CHAT, item, Place::Last).unwrap();
    assert!(now.life.start_next("one", None).await.is_some());
    let worker = now.work().await;
    let written = format!("queues/one.json.{}.tmp", std::process::id());
    let written = state.0.0.join(written);
    let made = std::process::Command::new("mkfifo").arg(&written).status();
    assert!(made.unwrap().success());
    tokio::spawn(worker.ends("error"));
    let folder = run::folder(&state.0.0, "one");
    let reads = tokio::task::spawn_blocking(move || {
        let mut words = String::new();
        let mut file = std::fs::File::open(written).unwrap();
        let kept = std::fs::read_dir(folder).unwrap().flatten();
        let is_kept = kept
            .map(|entry| entry.path())
            .any(|path| path.extension().is_some_and(|kind| kind == "json"));
        std::io::Read::read_to_string(&mut file, &mut words).unwrap();
        (is_kept, words)
    });
    let (is_kept, words) = timeout(SOON, reads).await.unwrap().unwrap();
    assert!(is_kept);
    assert!(words.len() > 1 << 16);
    now.is_free("one").await;
    assert_eq!(state.kept("one"), [""; 0]);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_message_that_waited_is_worked_on_only_for_who_is_signed_in() {
    let state = State::new();
    let mut now = state.serve();
    let item = Queued {
        session: "ended".to_owned(),
        ..waiting("Queued")
    };
    now.life.queues.add("one", CHAT, item, Place::Last).unwrap();
    let run = now.life.start_next("one", None).await.unwrap();
    now.is_free("one").await;
    assert_eq!(run.ended().0, Some("error"));
    now.asks_for_nothing();
    assert_eq!(now.life.queues.view("one", CHAT)["held"], true);
}

/// No browser signs in there, so a message that waits has none to its name.
#[tokio::test(flavor = "multi_thread")]
async fn a_message_that_waited_is_worked_on_where_nobody_signs_in() {
    let state = State::new();
    let mut now = state.serve_to(true);
    let item = Queued::new("Queued".to_owned()).unwrap();
    let queues = &now.life.queues;
    queues.add("local", CHAT, item, Place::Last).unwrap();
    assert!(now.life.start_next("local", None).await.is_some());
    let worker = now.work().await;
    assert_eq!(worker.words(), "Queued");
    worker.ends("done").await;
    now.is_free("local").await;
}

#[tokio::test(flavor = "multi_thread")]
async fn nothing_of_a_request_waits_after_its_browser_signed_out() {
    let state = State::new();
    let mut now = state.serve();
    let run = now.start(message("one", "1", CHAT)).await;
    let mut worker = now.work().await;
    assert!(now.life.adds(&run, &waiting("Added")));
    now.life.end_session("one", "browser");
    let told = worker.hear().await;
    assert_eq!(
        (&told["say"], &told["signed_out"]),
        (&json!("stop"), &json!(true))
    );
    worker.ends("stopped").await;
    now.is_free("one").await;
    assert_eq!(found(&state, "one"), [""; 0]);
    now.asks_for_nothing();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_removed_accounts_request_is_told_to_stop() {
    let state = State::new();
    let mut now = state.serve();
    now.start(message("one", "1", CHAT)).await;
    let mut worker = now.work().await;
    let db = Connection::open(state.0.0.join("access")).unwrap();
    db.execute("DELETE FROM approved_profile WHERE profile = 'one'", [])
        .unwrap();
    assert_eq!(worker.hear().await["say"], "stop");
    worker.ends("stopped").await;
    now.is_free("one").await;
}

#[tokio::test(flavor = "multi_thread")]
async fn an_account_that_cannot_be_looked_up_goes_on_for_a_moment_only() {
    let state = State::new();
    let life = state.serve().life;
    let access = Connection::open(state.0.0.join("access")).unwrap();
    let renames = |from: &str, to: &str| {
        let sql = format!("ALTER TABLE {from} RENAME TO {to}");
        access.execute_batch(&sql).unwrap();
    };
    renames("approved_profile", "elsewhere");
    assert!(life.approved("one"));
    let now = Instant::now();
    let long_ago = now.checked_sub(UNREAD * 2).unwrap();
    // It failed once, long ago, and nobody has asked since.
    *life.unread.lock().unwrap() = Some((long_ago, long_ago));
    assert!(life.approved("one"));
    *life.unread.lock().unwrap() = Some((long_ago, now));
    assert!(!life.approved("one"));
    renames("elsewhere", "approved_profile");
    assert!(life.approved("one"));
    renames("approved_profile", "elsewhere");
    assert!(life.approved("one")); // counted anew
}

#[tokio::test(flavor = "multi_thread")]
async fn only_the_browser_that_sent_a_request_adds_words_to_it() {
    let state = State::new();
    let now = state.serve();
    let run = now.start(message("one", "1", CHAT)).await;
    let other = Queued {
        session: "another".to_owned(),
        ..waiting("Added")
    };
    assert!(!now.life.adds(&run, &other));
    assert_eq!(found(&state, "one"), [""; 0]);
    assert!(now.life.adds(&run, &waiting("Added")));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_cut_request_has_the_owners_rights_only_while_its_account_does() {
    for (profile, is_owner) in [("one", true), ("two", false)] {
        let state = State::new();
        let mut first = state.serve();
        let send = Send {
            web_owner: true,
            ..message(profile, "1", CHAT)
        };
        first.start(send).await;
        let worker = first.work().await;
        first.python.abort();
        drop(worker);
        first.is_free(profile).await;

        let mut second = state.serve();
        let cut = second.life.reserve().await;
        tokio::spawn(Arc::clone(&second.life).resume(cut));
        let mut worker = second.work().await;
        let file = std::fs::read(worker.asked["file"].as_str().unwrap()).unwrap();
        let meta: Value = serde_json::from_slice(&file).unwrap();
        assert_eq!(meta["web_owner"], true);
        worker.answers(meta).await;
        let worker = second.work().await;
        assert_eq!(worker.asked["meta"]["web_owner"], is_owner);
        worker.ends("done").await;
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn what_a_crash_left_of_a_request_that_was_over_is_deleted() {
    let state = State::new();
    let life = state.serve().life;
    let folder = run::folder(life.root(), "one");
    std::fs::create_dir_all(folder.join("a.1.pictures")).unwrap();
    for name in [
        "a.1.ndjson",
        "a.1.cursor",
        "b.2.json.7.tmp",
        "b.2.json",
        "b.2.ndjson",
        "c.stop",
    ] {
        std::fs::write(folder.join(name), "words").unwrap();
    }
    life.reserve().await;
    let mut left = state.kept("one");
    left.sort();
    assert_eq!(left, ["b.2.json", "b.2.ndjson", "c.stop"]);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_message_replaced_as_the_program_dies_is_kept_and_not_done_again() {
    let state = State::new();
    let mut first = state.serve();
    first.start(message("one", "1", CHAT)).await;
    let mut worker = first.work().await;
    worker.keeps().await;
    let how = Manner {
        settles: false,
        replaces: true,
    };
    assert!(first.life.stop("one", "1", "", how));
    first.python.abort();
    drop(worker);
    let folder = run::folder(first.life.root(), "one");
    let file = folder.join(format!("{CHAT}.1.json"));
    let died = std::fs::read(&file).unwrap();
    assert!(file.with_extension("stopped").exists());
    first.is_free("one").await;
    std::fs::write(&file, &died).unwrap(); // as it was when the program died
    std::fs::write(file.with_extension("stopped"), "replaced").unwrap();

    let mut second = state.serve();
    let cut = second.life.reserve().await;
    tokio::spawn(Arc::clone(&second.life).resume(cut));
    let mut worker = second.work().await;
    worker.answers(serde_json::from_slice(&died).unwrap()).await;
    let mut worker = second.work().await;
    assert_eq!(
        (&worker.asked["do"], &worker.asked["replaced"]),
        (&json!("keep"), &json!(true))
    );
    worker.answers(json!(true)).await;
    second.is_free("one").await;
    assert_eq!(state.kept("one"), [""; 0]);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_message_replaced_in_the_line_is_kept_later_when_the_python_server_is_gone() {
    let state = State::new();
    let mut first = state.serve();
    first.start(message("two", "1", CHAT)).await;
    let holds = first.work().await;
    let run = first.start(message("one", "2", CHAT)).await;
    let how = Manner {
        settles: true,
        replaces: true,
    };
    assert!(first.life.stop("one", "2", "", how));
    let keeps = first.work().await;
    assert_eq!(keeps.asked["do"], "keep");
    first.python.abort();
    // With the server, each of its workers ends.
    drop((holds, keeps));
    first.is_free("one").await;
    assert_eq!(run.ended().0, None);
    let names = [format!("{CHAT}.2.json"), format!("{CHAT}.2.stopped")];
    assert!(names.iter().all(|name| state.kept("one").contains(name)));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_name_that_waits_is_never_asked_for_once_the_access_is_gone() {
    for is_told in [true, false] {
        let state = State::new();
        let mut now = state.serve();
        // Somebody has the only turn, so the name of the chat waits.
        let asked = line::Asked {
            profile: "two".to_owned(),
            ..line::Asked::default()
        };
        let Ok(taken) = now.life.line.admit(asked, false).await else {
            panic!("nobody else is there");
        };
        taken.seat(|_| ()).await.unwrap();
        let title = Title {
            chat: CHAT.to_owned(),
            until: nanos() + 60_000_000_000,
            words: "Words".to_owned(),
            reply: "A reply".to_owned(),
        };
        now.life.name(("one", "1", "browser"), title);
        if is_told {
            now.life.stop_account("one");
        } else {
            let db = Connection::open(state.0.0.join("access")).unwrap();
            db.execute("DELETE FROM approved_profile WHERE profile = 'one'", [])
                .unwrap();
        }
        let worker = now.work().await;
        assert_eq!(worker.asked["do"], "title");
        assert_eq!(worker.asked["infers"], false, "told of it: {is_told}");
        now.asks_for_nothing();
        drop(taken);
    }
}

/// A command beside the chat has news, as its tender tells them.
fn tells(now: &Serves, news: &str) -> Key {
    let key = now.life.key("one", CHAT).expect("the chat is known");
    now.life.engines.rooms.tells(&key, vec![news.to_owned()]);
    key
}

#[tokio::test(flavor = "multi_thread")]
async fn a_command_that_ends_begins_a_turn_but_not_without_end() {
    let state = State::new();
    let mut now = state.serve();
    now.start(message("one", "1", CHAT)).await;
    now.work().await.ends("done").await;
    now.is_free("one").await;
    for turn in 0..MOST_ALONE {
        let news = format!("Background command b{turn} ended.");
        tells(&now, &news);
        let worker = now.work().await;
        assert_eq!(worker.words(), woken(&news));
        let going_on = now.life.going_on("one", CHAT).await;
        assert_eq!(going_on["running"]["message"], news);
        assert_eq!(going_on["running"]["woken"], true);
        worker.ends("done").await;
        now.is_free("one").await;
    }
    // From here on it waits for the user, whose message takes the news along.
    let news = "Background command b99 ended.";
    let old = tells(&now, news);
    let queue = now.life.queues.view("one", CHAT);
    assert_eq!(
        (&queue["held"], &queue["items"][0]["text"]),
        (&json!(true), &json!(news))
    );
    now.asks_for_nothing();
    now.start(message("one", "2", CHAT)).await;
    let worker = now.work().await;
    assert_eq!(worker.words(), "Words of 2");
    assert_eq!(now.life.queues.view("one", CHAT)["items"], json!([]));
    // Nothing kept the chat here, so it has a new conversation, and only this one is known of.
    let key = now.life.key("one", CHAT).unwrap();
    assert_ne!(key, old);
    assert_eq!(now.life.engines.rooms.news(&key), [news]);
    assert_eq!(lock(&now.life.asked).len(), 1);
    worker.ends("done").await;
    now.is_free("one").await;
    // The count began anew.
    tells(&now, news);
    now.work().await.ends("done").await;
    now.is_free("one").await;
}

#[tokio::test(flavor = "multi_thread")]
async fn news_wait_while_another_chat_works_and_for_a_browser_that_signed_out() {
    let state = State::new();
    let mut now = state.serve();
    now.start(message("one", "1", CHAT)).await;
    now.work().await.ends("done").await;
    now.is_free("one").await;
    now.start(message("one", "2", OTHER)).await;
    let other = now.work().await;
    let news = "Background command b1 ended.";
    tells(&now, news);
    now.asks_for_nothing();
    other.ends("done").await;
    let worker = now.work().await;
    assert_eq!(worker.words(), woken(news));
    worker.ends("done").await;
    now.is_free("one").await;
    let key = now.life.key("one", CHAT).unwrap();
    now.life.end_session("one", "browser");
    now.life.engines.rooms.tells(&key, vec![news.to_owned()]);
    now.asks_for_nothing();
    assert_eq!(now.life.queues.view("one", CHAT)["items"], json!([]));
    assert_eq!(now.life.engines.rooms.news(&key), [news]);
}

#[test]
fn a_chat_that_begins_with_a_file_has_the_name_of_it() {
    let line = |name: &str| ATTACHED.replace("{path}", &format!("attachments/{name}"));
    assert_eq!(first_title(&line("plan [2].pdf")), "plan [2].pdf");
    let words = format!("Compare these\n\n{}", line("a.txt"));
    assert_eq!(first_title(&words), "Compare these");
}

/// The commands beside a chat go on without the browser that asked for them, but not under maintenance.
#[tokio::test(flavor = "multi_thread")]
async fn commands_outlive_a_sign_out_and_end_for_a_tester_under_maintenance() {
    use crate::engine::rooms::{Room, Task};
    let state = State::new();
    let mut now = state.serve();
    now.start(message("one", "1", CHAT)).await;
    let worker = now.work().await;
    let key = now.life.key("one", CHAT).unwrap();
    let (room, _orders) = Room::new();
    let task = Task {
        id: "b1".to_owned(),
        command: "make".to_owned(),
        ..Task::default()
    };
    now.life.engines.rooms.shows(&key, &room, vec![task]);
    now.life.end_session("one", "browser");
    worker.ends("stopped").await;
    now.is_free("one").await;
    assert_eq!(now.life.engines.rooms.of(&key).0.len(), 1);

    let ears = Ears(Arc::downgrade(&now.life));
    assert_eq!((ears.ends("one"), ears.ends("two")), (None, None));
    std::fs::write(state.0.0.join("maintenance"), "").unwrap();
    assert_eq!(
        (ears.ends("one"), ears.ends("two")),
        (None, Some(Why::Closed))
    );
    assert_eq!(ears.ends("nobody"), Some(Why::Revoked));
}
