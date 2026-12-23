//! A toolbox by itself, as a Rust program has it. What each call does is tested in its own crate.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    fs,
    net::{IpAddr, SocketAddr},
    path::Path,
    process::Command,
    sync::{
        Condvar,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
};

use jarvis_system::{
    folder::Private,
    scope::{self, Job, Ran, Trouble},
};
use jarvis_tools_media::Piece;
use jarvis_tools_processes::{
    Space,
    drives::{Drive, Unknown},
};
use jarvis_tools_spotify::Memory;
use jarvis_tools_web::wire::{Later, Opened, Secure};
use serde_json::json;
use tokio::io::{AsyncReadExt as _, AsyncWriteExt as _, duplex};

use super::*;

/// Enough for a busy PC, and far less than anything here goes on by itself.
const LONG: Duration = Duration::from_secs(20);

/// Sites that set a cookie, and what they were asked. `hangs.example` never answers, and
/// `fails.example` ends the call from inside.
#[derive(Default)]
struct Sites(Mutex<Vec<String>>);

impl Wire for Sites {
    fn resolve<'a>(&'a self, host: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async move {
            lock(&self.0).push(host.to_owned());
            assert_ne!(host, "fails.example", "made to fail");
            if host == "hangs.example" {
                std::future::pending::<()>().await;
            }
            Ok(vec![[93, 184, 215, 14].into()])
        })
    }

    fn open<'a>(&'a self, _: SocketAddr, _: Option<Secure<'a>>) -> Later<'a, io::Result<Opened>> {
        Box::pin(async move {
            let (mut site, ours) = duplex(64 * 1024);
            let mut asked = vec![0; 8 * 1024];
            tokio::spawn(async move {
                let size = site.read(&mut asked).await.unwrap();
                let asked = String::from_utf8_lossy(&asked[..size]).to_lowercase();
                let body = if asked.contains("cookie: seen=1") {
                    "again"
                } else {
                    "new"
                };
                let head = "HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nSet-Cookie: seen=1\r\n";
                let size = body.len();
                let said =
                    format!("{head}Connection: close\r\nContent-Length: {size}\r\n\r\n{body}");
                site.write_all(said.as_bytes()).await.unwrap();
            });
            Ok(Opened {
                stream: Box::new(ours),
                http2: false,
            })
        })
    }
}

/// Runs a real program for each command, which would go on for minutes, with a folder that goes with it.
struct Runs {
    folders: PathBuf,
    begun: Mutex<Vec<u32>>,
}

impl Runner for Runs {
    fn run(&self, job: Job, stop: Stop) -> scope::Later<'_, Result<Ran, Trouble>> {
        let folder = Private::new(&self.folders, "command-").unwrap();
        let mut child = Command::new("/usr/bin/sleep").arg("300").spawn().unwrap();
        lock(&self.begun).push(child.id());
        let (send, ended) = tokio::sync::oneshot::channel();
        thread::spawn(move || {
            let _held = (job.holds, folder);
            while !stop.is_set() {
                thread::sleep(Duration::from_millis(5));
            }
            thread::sleep(Duration::from_millis(200)); // as a scope takes a while to end
            child.kill().unwrap();
            child.wait().unwrap();
            let _ = send.send(());
        });
        Box::pin(async move {
            ended.await.unwrap();
            Err(Trouble::Stopped { ended: true })
        })
    }

    fn listeners(&self, _: &str) -> std::collections::BTreeSet<SocketAddr> {
        [SocketAddr::from(([127, 0, 0, 1], 5173))].into()
    }
}

/// A PC whose measurements take until the test lets them go, or fail.
#[derive(Default)]
struct Slow {
    fails: AtomicBool,
    measuring: AtomicUsize,
    go: (Mutex<bool>, Condvar),
}

impl Slow {
    fn let_go(&self) {
        *lock(&self.go.0) = true;
        self.go.1.notify_all();
    }
}

impl Pc for Slow {
    fn pause(&self, _: Duration) {
        assert!(!self.fails.load(Ordering::Acquire), "made to fail");
        self.measuring.fetch_add(1, Ordering::AcqRel);
        let mut go = lock(&self.go.0);
        while !*go {
            go = self.go.1.wait(go).unwrap();
        }
        self.measuring.fetch_sub(1, Ordering::AcqRel);
    }

    fn space(&self, _: &Path) -> Option<Space> {
        None
    }

    fn drives(&self, _: Duration) -> Result<Vec<Drive>, Unknown> {
        Err(Unknown::NoAnswer)
    }
}

/// Says no to whatever it is asked.
struct Nobody;

impl Gate for Nobody {
    fn may_open<'a>(&'a self, _: &'a str) -> Later<'a, bool> {
        Box::pin(async { false })
    }
}

impl jarvis_tools_media::Caller for Nobody {
    fn started(&self, _: &str, _: &str) {}

    fn hear<'a>(&'a self, _: Piece<'a>) -> Later<'a, Option<String>> {
        Box::pin(async { None })
    }

    fn show<'a>(&'a self, _: &'a str, _: &'a Path) -> Later<'a, bool> {
        Box::pin(async { false })
    }
}

impl jarvis_tools_spotify::Caller for Nobody {
    fn sounds(&self, names: Vec<String>) -> Later<'_, Vec<Option<String>>> {
        Box::pin(async move { vec![None; names.len()] })
    }

    fn keep(&self, _: &Memory) -> Later<'_, ()> {
        Box::pin(async {})
    }

    fn may_save(&self) -> Later<'_, bool> {
        Box::pin(async { false })
    }
}

impl switching::Caller for Nobody {
    fn own<'a>(&'a self, _: &'a str) -> Later<'a, Option<bool>> {
        Box::pin(async { None })
    }

    fn audit(&self, _: &str, _: Value) {}

    fn started(&self, _: &str) {}
}

impl lookups::Caller for Nobody {
    fn look_up<'a>(&'a self, _: &'a str, _: Value) -> Later<'a, Value> {
        Box::pin(async { Value::Null })
    }

    fn tell(&self, _: Value) {}
}

/// A toolbox with all that stands around it.
struct Made {
    toolbox: Toolbox,
    lines: Arc<Mutex<Vec<String>>>,
    sites: Arc<Sites>,
    runs: Arc<Runs>,
    pc: Arc<Slow>,
    folders: Private,
}

fn made() -> Made {
    let folders = Private::new(&std::env::temp_dir(), "jarvis-toolbox-").unwrap();
    let runs = Arc::new(Runs {
        folders: folders.path().to_owned(),
        begun: Mutex::default(),
    });
    let (sites, pc) = (Arc::new(Sites::default()), Arc::new(Slow::default()));
    let lines = Arc::<Mutex<Vec<String>>>::default();
    let log = lines.clone();
    let log: log::Place = Arc::new(move |line| lock(&log).push(line.to_owned()));
    let place = Place {
        runner: runs.clone(),
        pc: pc.clone(),
        ..Place::here("/nonexistent", Some(log))
    };
    Made {
        toolbox: Toolbox::new(place, sites.clone()).unwrap(),
        lines,
        sites,
        runs,
        pc,
        folders,
    }
}

fn call(name: &str, args: Value, setting: Value) -> Call {
    Call {
        request: "0f3c5a7e".into(),
        session: "s".into(),
        name: name.into(),
        args,
        setting,
    }
}

fn page(site: &str) -> Call {
    let args = json!({"url": format!("http://{site}/"), "limit": 1000});
    call("fetch", args, Value::Null)
}

fn sum() -> Call {
    call("calculate", json!({"expression": "6 * 7"}), Value::Null)
}

fn shell() -> Call {
    let args = json!({"command": "sleep 300", "unit": "jarvis-shell-test", "until": 1e12});
    let setting = json!({
        "home": "/home/me", "workspace": null, "timeout_s": 300.0, "memory_max_mib": 64,
        "cpu_percent": 100, "tasks_max": 8, "room": 1000,
    });
    call("pc_shell", args, setting)
}

/// A command that goes on after its call.
fn server(folders: &Private) -> Call {
    let project = folders.path().join("project");
    fs::create_dir_all(&project).unwrap();
    let args = json!({
        "command": "serve", "folder": project, "unit": "jarvis-coding-test", "until": 1e12, "id": "one",
        "whose": "me",
    });
    let boundary = json!({
        "home": folders.path(), "read_roots": [folders.path()], "write_roots": [folders.path()],
        "deny": [], "deny_paths": [], "protected": [], "hidden_allow": [], "workspace": null,
        "workspace_given": null, "opens_every_name": false,
    });
    let setting = json!({
        "boundary": boundary, "tools": [], "author": "Ada", "bwrap": "/usr/bin/bwrap",
        "background_max_s": 60.0, "max_background": 1, "timeout_s": 300.0, "memory_max_mib": 64,
        "cpu_percent": 100, "tasks_max": 8, "room": 1000,
    });
    call("start_command", args, setting)
}

fn stop_server() -> Call {
    let args = json!({"id": "one", "whose": "me"});
    call("stop_command", args, Value::Null)
}

/// Measures, which nothing but the PC can end.
fn measure() -> Call {
    let setting = json!({
        "processes": "/nonexistent", "user": 1000, "own": 1, "now": 0.0, "ticks": 100.0, "page": 4096,
        "processors": 1.0, "socket": null,
    });
    call("find_processes", json!({}), setting)
}

impl Toolbox {
    fn asked(&self, call: Call) -> Running {
        self.begin(call, &Stop::default(), Arc::new(Nobody))
    }

    fn answer(&self, call: Call) -> Result<Value, Lost> {
        ended(self.asked(call))
    }
}

fn ended(running: Running) -> Result<Value, Lost> {
    running
        .wait(LONG)
        .unwrap_or_else(|_| unreachable!("it ends in time"))
}

fn until(what: impl Fn() -> bool) {
    let over = Instant::now() + LONG;
    while !what() {
        assert!(Instant::now() < over);
        thread::sleep(Duration::from_millis(5));
    }
}

fn is_there(program: u32) -> bool {
    Path::new(&format!("/proc/{program}")).exists()
}

fn text(answer: &Result<Value, Lost>) -> &str {
    match answer.as_ref().unwrap()["data"].as_str() {
        Some("bmV3") => "new",
        Some("YWdhaW4=") => "again",
        _ => unreachable!("{answer:?}"),
    }
}

#[test]
fn two_of_them_share_no_conversation() {
    let (one, other) = (made(), made());
    let ask = |of: &Made| text(&of.toolbox.answer(page("a.example"))).to_owned();
    assert_eq!((ask(&one), ask(&one)), ("new".into(), "again".into()));
    assert_eq!(ask(&other), "new");
    let elsewhere = Call {
        session: "another".into(),
        ..page("a.example")
    };
    assert_eq!(text(&one.toolbox.answer(elsewhere)), "new");
    one.toolbox.forget("s");
    assert_eq!((ask(&one), ask(&other)), ("new".into(), "again".into()));
}

#[test]
fn the_end_of_one_is_not_the_end_of_another() {
    let (one, other) = (made(), made());
    for of in [&one, &other] {
        let said = of.toolbox.answer(server(&of.folders)).unwrap();
        assert_eq!(said["done"]["ok"], true, "{said}");
        until(|| !lock(&of.runs.begun).is_empty()); // it is said to listen before it does
    }
    let hangs = other.toolbox.asked(page("hangs.example"));
    let (ours, theirs) = (lock(&one.runs.begun)[0], lock(&other.runs.begun)[0]);
    drop(one);
    assert!(!is_there(ours));
    assert!(is_there(theirs));
    assert!(hangs.wait(Duration::from_millis(50)).is_err());
    let said = other.toolbox.answer(stop_server()).unwrap();
    assert_eq!(said["done"]["ok"], true, "{said}");
    assert!(!is_there(theirs));
    let third = made();
    let said = third.toolbox.answer(stop_server());
    assert_eq!(said, Ok(json!({"unknown": true})));
}

#[test]
fn a_call_that_is_stopped_ends_what_it_started_and_answers() {
    let made = made();
    let (stop, other) = (Stop::default(), made.toolbox.asked(page("hangs.example")));
    // A stop may be the whole request's: the end of one call leaves it alone.
    let first = made.toolbox.begin(stop_server(), &stop, Arc::new(Nobody));
    assert_eq!(ended(first), Ok(json!({"unknown": true})));
    assert!(!stop.is_set());

    let running = made.toolbox.begin(shell(), &stop, Arc::new(Nobody));
    until(|| !lock(&made.runs.begun).is_empty());
    let Err(running) = running.wait(Duration::from_millis(50)) else {
        unreachable!("nothing stopped it yet")
    };
    stop.set();
    assert_eq!(ended(running), Ok(json!({"stopped": true, "ended": true})));
    assert!(!is_there(lock(&made.runs.begun)[0]));
    assert!(other.wait(Duration::from_millis(50)).is_err());
}

#[test]
fn a_call_that_nobody_waits_for_is_cancelled() {
    let made = made();
    drop(made.toolbox.asked(shell()));
    let reads = made.toolbox.asked(measure());
    let its = reads.canceller().stop;
    drop(reads);
    assert!(its.is_set()); // nothing else ends work that waits for the disk
    let running = made.toolbox.asked(shell());
    let hangs = made.toolbox.asked(page("hangs.example"));
    until(|| !lock(&made.sites.0).is_empty());
    for call in [&running, &hangs] {
        call.canceller().cancel();
    }
    assert_eq!(ended(running), Err(Lost::Cancelled));
    assert_eq!(ended(hangs), Err(Lost::Cancelled));
    until(|| lock(&made.toolbox.held.under_way).calls.is_empty());
    until(|| !lock(&made.runs.begun).iter().any(|one| is_there(*one)));
    assert!(made.toolbox.answer(sum()).is_ok());
    made.pc.let_go();
}

#[test]
fn a_call_that_panics_costs_no_other() {
    let made = made();
    let other = made.toolbox.asked(page("hangs.example"));
    made.pc.fails.store(true, Ordering::Release);
    for _ in 0..=AT_ONCE {
        let failed = made.toolbox.answer(page("fails.example"));
        assert_eq!(failed, Err(Lost::Panicked));
        assert_eq!(made.toolbox.answer(measure()), Ok(json!({})));
    }
    assert_eq!(made.toolbox.answer(sum()), Ok(json!({"answer": "42"})));
    assert_eq!(text(&made.toolbox.answer(page("a.example"))), "new");
    assert_eq!(text(&made.toolbox.answer(page("a.example"))), "again");
    assert!(other.wait(Duration::from_millis(50)).is_err());
}

#[test]
fn more_calls_than_its_limit_wait_for_a_turn() {
    let (made, other) = (made(), made());
    let hang = || made.toolbox.asked(page("hangs.example"));
    let mut hanging: Vec<_> = (0..AT_ONCE).map(|_| hang()).collect();
    until(|| lock(&made.sites.0).len() == AT_ONCE);
    let waits = made.toolbox.asked(sum());
    let Err(waits) = waits.wait(Duration::from_millis(100)) else {
        unreachable!("there is no turn for it")
    };
    assert!(other.toolbox.answer(sum()).is_ok());
    hanging.pop();
    assert!(ended(waits).is_ok());
}

/// Reads a file that cannot be opened, which the log is told of.
fn unopened(folders: &Private) -> Call {
    let file = folders.path().join("socket");
    let _ = std::os::unix::net::UnixListener::bind(&file).unwrap();
    let boundary = json!({
        "home": "/nonexistent", "read_roots": ["/"], "write_roots": [], "deny": [], "deny_paths": [],
        "protected": [], "hidden_allow": [], "workspace": null, "workspace_given": null,
        "opens_every_name": false,
    });
    let setting = json!({"boundary": boundary, "room": 4000});
    call("read_file", json!({"path": file}), setting)
}

/// In a process of its own, as the panics are the whole process's. The standard error of a command of the
/// user's is their terminal.
#[test]
fn the_log_of_each_goes_where_its_caller_says_and_nowhere_else() {
    if std::env::var_os(ALONE).is_none() {
        let name = "tests::the_log_of_each_goes_where_its_caller_says_and_nowhere_else";
        let child = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", name, "--nocapture"])
            .env(ALONE, "1")
            .output()
            .unwrap();
        assert!(child.status.success(), "{child:?}");
        assert_eq!(String::from_utf8_lossy(&child.stderr), "");
        return;
    }
    log::quiet_panics("test");
    let (one, other) = (made(), made());
    let said = one.toolbox.answer(unopened(&one.folders)).unwrap();
    assert!(said.get("failed").is_some(), "{said}");
    one.pc.fails.store(true, Ordering::Release);
    assert_eq!(one.toolbox.answer(measure()), Ok(json!({}))); // on a thread that may wait
    let failed = one.toolbox.answer(page("fails.example")); // on one of the two
    assert_eq!(failed, Err(Lost::Panicked));
    let events = |of: &Made| -> Vec<Value> {
        let lines = lock(&of.lines);
        let events = lines.iter().map(|line| {
            let line: Value = serde_json::from_str(line).unwrap();
            line["event"].clone()
        });
        events.collect()
    };
    let expected = ["files.failed", "program.panicked", "program.panicked"];
    assert_eq!(events(&one), expected);
    assert!(events(&other).is_empty());
    other.toolbox.answer(unopened(&other.folders)).unwrap();
    assert_eq!((events(&one).len(), events(&other).len()), (3, 1));
}

const ALONE: &str = "JARVIS_TEST_ALONE";

/// In a process of its own, whose threads and open files are nobody else's.
#[test]
fn nothing_is_left_of_one_that_is_dropped() {
    if std::env::var_os(ALONE).is_none() {
        let name = "tests::nothing_is_left_of_one_that_is_dropped";
        let child = Command::new(std::env::current_exe().unwrap())
            .args(["--exact", name, "--nocapture"])
            .env(ALONE, "1")
            .output()
            .unwrap();
        assert!(child.status.success(), "{child:?}");
        return;
    }
    let count = |what: &str| fs::read_dir(format!("/proc/self/{what}")).unwrap().count();
    drop(made()); // after the first one, tokio keeps two sockets for signals, whoever asks for it next
    until(|| count("task") == 2); // the test's own thread, and the one that waits for it
    let before = (count("task"), count("fd"));
    let Made {
        toolbox,
        lines: _,
        sites,
        runs,
        pc,
        folders,
    } = made();
    toolbox.answer(server(&folders)).unwrap();
    let running = [shell(), page("hangs.example"), measure()].map(|call| toolbox.asked(call));
    until(|| lock(&runs.begun).len() == 2 && !lock(&sites.0).is_empty());
    until(|| pc.measuring.load(Ordering::Acquire) == 1);
    let later = thread::spawn({
        let pc = pc.clone();
        move || {
            thread::sleep(Duration::from_millis(300));
            pc.let_go();
        }
    });
    assert!(count("task") > before.0);

    drop(toolbox);
    assert_eq!(pc.measuring.load(Ordering::Acquire), 0);
    assert!(!lock(&runs.begun).iter().any(|one| is_there(*one)));
    let left = fs::read_dir(folders.path()).unwrap().flatten();
    let left: Vec<_> = left.map(|one| one.file_name()).collect();
    assert_eq!(left, ["project"]);
    for call in running {
        assert_eq!(ended(call), Err(Lost::Cancelled));
    }
    later.join().unwrap();
    drop(folders);
    // Linux takes a moment to let go of a thread.
    until(|| (count("task"), count("fd")) == before);
}

/// Where a runtime of its own may not be dropped, nor waited for.
#[tokio::test]
async fn it_may_be_used_and_dropped_on_another_runtime() {
    let made = made();
    let answer = made.toolbox.asked(sum()).await;
    assert_eq!(answer, Ok(json!({"answer": "42"})));
    let running = made.toolbox.asked(shell());
    until(|| !lock(&made.runs.begun).is_empty());
    made.toolbox.finish().await;
    assert_eq!(running.await, Err(Lost::Cancelled));
    assert!(!is_there(lock(&made.runs.begun)[0]));
    let began = Instant::now();
    drop(made.toolbox);
    assert!(began.elapsed() < LONG);
}
