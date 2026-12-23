//! What a request and a login must do, from the cases Python is held to as well
//! (`contracts/cases/spotify_requests.json`, `tests/test_spotify_cases.py`), and what only a program
//! that may end must do.
//!
//! The network, the clock and the token files are this test's own.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    fs, io,
    net::{IpAddr, SocketAddr},
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, MutexGuard,
        atomic::{AtomicUsize, Ordering},
    },
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use http::Method;
use jarvis_system::until::Until;
use jarvis_tools_spotify::{
    api::{Api, Request},
    failed::{Done, Failed},
    tokens::{Login, Refreshing, Tokens, forget},
    world::World,
};
use jarvis_tools_web::{
    client::Client,
    wire::{Later, Opened, Secure, Wire},
};
use serde_json::{Map, Value, json};
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _, DuplexStream, duplex},
    time::timeout,
};

static FOLDERS: AtomicUsize = AtomicUsize::new(0);

fn cases(about: &str) -> Vec<Value> {
    let path =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/cases/spotify_requests.json");
    let mut cases: Value = serde_json::from_slice(&fs::read(path).unwrap()).unwrap();
    serde_json::from_value(cases[about].take()).unwrap()
}

fn list(value: &Value) -> Vec<Value> {
    value.as_array().cloned().unwrap_or_default()
}

/// A folder of this test's own, removed with it.
struct Folder(PathBuf);

impl Folder {
    fn new() -> Self {
        let number = FOLDERS.fetch_add(1, Ordering::Relaxed);
        let name = format!("jarvis-tools-spotify-{}-{number}", std::process::id());
        let path = std::env::temp_dir().join(name);
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    fn login(&self) -> Login {
        Login {
            client_id: "client".into(),
            file: self.0.join("token.json"),
        }
    }

    fn write(&self, file: &Value) {
        if file.is_null() {
            return;
        }
        let bytes = match file {
            Value::Array(bytes) => serde_json::from_value(bytes.clone().into()).unwrap(),
            Value::String(text) => text.clone().into_bytes(),
            record => record.to_string().into_bytes(),
        };
        fs::write(self.login().file, bytes).unwrap();
        fs::set_permissions(self.login().file, fs::Permissions::from_mode(0o600)).unwrap();
    }

    fn read(&self) -> Value {
        fs::read(self.login().file)
            .map_or(Value::Null, |text| serde_json::from_slice(&text).unwrap())
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[derive(Default)]
struct Clock {
    now: Mutex<f64>,
    slept: Mutex<Vec<f64>>,
}

impl World for Clock {
    fn now(&self) -> Later<'_, f64> {
        Box::pin(async { *self.now.lock().unwrap() })
    }

    fn wall(&self) -> Later<'_, f64> {
        Box::pin(async {
            let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap();
            now.as_secs_f64()
        })
    }

    fn sleep(&self, seconds: f64) -> Later<'_, ()> {
        Box::pin(async move {
            // A date has whole seconds.
            let seconds = if seconds < 1.0 {
                seconds
            } else {
                seconds.round()
            };
            self.slept.lock().unwrap().push(seconds);
            *self.now.lock().unwrap() += seconds;
        })
    }

    fn sample(&self, _: usize, count: usize) -> Later<'_, Vec<usize>> {
        Box::pin(async move { (0..count).collect() })
    }
}

/// A clock on which the login cases begin at 0.
struct Start;

impl World for Start {
    fn now(&self) -> Later<'_, f64> {
        Box::pin(async { 0.0 })
    }

    fn wall(&self) -> Later<'_, f64> {
        Box::pin(async { 0.0 })
    }

    fn sleep(&self, _: f64) -> Later<'_, ()> {
        Box::pin(async {})
    }

    fn sample(&self, _: usize, _: usize) -> Later<'_, Vec<usize>> {
        Box::pin(async { Vec::new() })
    }
}

/// What Spotify and its token service still have to answer, and what they were asked.
#[derive(Default)]
struct Seen {
    answers: Vec<Value>,
    grants: Vec<Value>,
    asks: usize,
    tokens: Vec<String>,
    forms: Vec<Value>,
}

#[derive(Clone, Default)]
struct Net {
    seen: Arc<Mutex<Seen>>,
    /// How long a connection and an answer take.
    opens: Duration,
    lasts: Duration,
}

/// A code with its callback and verifier.
const CODE: [&str; 3] = ["c", "http://127.0.0.1:1/callback", "v"];
/// Long enough for every test.
const MINUTE: Duration = Duration::from_secs(60);
const SPOTIFY: [u8; 4] = [1, 1, 1, 1];
const ACCOUNTS: [u8; 4] = [1, 1, 1, 2];

impl Net {
    fn seen(&self) -> MutexGuard<'_, Seen> {
        self.seen.lock().unwrap()
    }
}

impl Wire for Net {
    fn resolve<'a>(&'a self, host: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        let address = match host {
            "api.spotify.com" => SPOTIFY,
            "accounts.spotify.com" => ACCOUNTS,
            other => panic!("{other} is not Spotify's"),
        };
        Box::pin(async move { Ok(vec![address.into()]) })
    }

    fn open<'a>(
        &'a self,
        address: SocketAddr,
        secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        Box::pin(async move {
            assert!(secure.is_some(), "a token goes out encrypted alone");
            tokio::time::sleep(self.opens).await;
            let accounts = address.ip() == IpAddr::from(ACCOUNTS);
            {
                let mut seen = self.seen();
                let next = if accounts {
                    &mut seen.grants
                } else {
                    &mut seen.answers
                };
                if next.first().is_some_and(|next| next == "refused") {
                    next.remove(0);
                    seen.asks += usize::from(!accounts);
                    return Err(io::ErrorKind::ConnectionRefused.into());
                }
            }
            let (ours, theirs) = duplex(65_536);
            tokio::spawn(serve(theirs, self.clone(), accounts));
            Ok(Opened {
                stream: Box::new(ours),
                http2: false,
            })
        })
    }
}

async fn serve(mut stream: DuplexStream, net: Net, accounts: bool) {
    let mut head = Vec::new();
    while !head.ends_with(b"\r\n\r\n") {
        let Ok(byte) = stream.read_u8().await else {
            return;
        };
        head.push(byte);
    }
    let head = String::from_utf8(head).unwrap();
    let field = |name: &str| {
        let mut lines = head.lines().filter_map(|line| line.split_once(": "));
        lines
            .find(|(key, _)| key.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.to_owned())
    };
    let size = field("content-length").map_or(0, |size| size.parse().unwrap());
    let mut body = vec![0; size];
    stream.read_exact(&mut body).await.unwrap();
    let answer = {
        let mut seen = net.seen();
        if accounts {
            let form = url::form_urlencoded::parse(&body);
            let form: Map<String, Value> = form
                .map(|(key, value)| (key.into_owned(), value.into()))
                .collect();
            seen.forms.push(form.into());
            seen.grants.remove(0)
        } else {
            seen.asks += 1;
            seen.tokens.extend(field("authorization"));
            seen.answers.remove(0)
        }
    };
    tokio::time::sleep(net.lasts).await;
    match answer.as_str() {
        Some("slow") => std::future::pending().await,
        Some(_) => return,
        None => {}
    }
    let body = match answer.get("json") {
        Some(body) => body.to_string(),
        None => answer["text"].as_str().unwrap_or_default().to_owned(),
    };
    let mut said = format!(
        "HTTP/1.1 {} X\r\nConnection: close\r\nContent-Length: {}\r\n",
        answer["status"],
        body.len()
    );
    for (name, value) in answer["headers"].as_object().unwrap_or(&Map::new()) {
        said.push_str(&format!("{name}: {}\r\n", header(value.as_str().unwrap())));
    }
    let _ = stream
        .write_all(format!("{said}\r\n{body}").as_bytes())
        .await;
}

/// A header's value; `in N seconds` is a date that far from now.
fn header(value: &str) -> String {
    let Some(ahead) = value.strip_prefix("in ") else {
        return value.to_owned();
    };
    let ahead: i64 = ahead.trim_end_matches(" seconds").parse().unwrap();
    let now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap();
    let at = i64::try_from(now.as_secs()).unwrap() + ahead;
    jiff::fmt::rfc2822::DateTimePrinter::new()
        .timestamp_to_rfc9110_string(&jiff::Timestamp::from_second(at).unwrap())
        .unwrap()
}

fn tokens(net: &Net, folder: &Folder, world: Arc<dyn World>, refreshing: &Refreshing) -> Tokens {
    let client = Client::new(Arc::new(net.clone()), "/nonexistent");
    Tokens::new(folder.login(), client, world, refreshing.clone())
}

/// What went wrong as the cases write it, or null when nothing did.
fn failure<T>(done: &Done<T>) -> Value {
    let Err(failed) = done else {
        return Value::Null;
    };
    let Failed {
        status,
        reason,
        outside,
        ..
    } = failed;
    let mut said = json!({"kind": failed.kind, "text": failed.words});
    if *outside {
        said["outside"] = true.into();
    }
    if let Some(status) = status {
        said["status"] = (*status).into();
    }
    if !reason.is_empty() {
        said["reason"] = reason.clone().into();
    }
    said
}

#[tokio::test(start_paused = true)]
async fn a_request_goes_as_the_case_says() {
    for case in cases("requests") {
        let (net, folder, clock) = (Net::default(), Folder::new(), Arc::new(Clock::default()));
        folder
            .write(&json!({"access_token": "acc-0", "refresh_token": "ref-0", "expires_at": 1e11}));
        let client = Client::new(Arc::new(net.clone()), "/nonexistent");
        let tokens = tokens(&net, &folder, clock.clone(), &Refreshing::default());
        let api = Api::new(tokens, client, clock.clone()).until(Until::after(MINUTE));
        for step in list(&case["steps"]) {
            *clock.now.lock().unwrap() += step["after"].as_f64().unwrap_or_default();
            clock.slept.lock().unwrap().clear();
            *net.seen() = Seen {
                answers: list(&step["answers"]),
                grants: list(&step["grants"]),
                ..Seen::default()
            };
            let (method, path) = step["ask"].as_str().unwrap().split_once(' ').unwrap();
            let method = Method::from_bytes(method.as_bytes()).unwrap();

            let done = api.request(method, Request::to(path)).await;

            let about = format!("{}: {step}", case["about"]);
            assert_eq!(failure(&done), step["fails"], "{about}");
            assert_eq!(done.unwrap_or_default(), step["gives"], "{about}");
            let seen = net.seen();
            assert_eq!(seen.asks, step["asks"], "{about}");
            assert_eq!(
                json!(*clock.slept.lock().unwrap()),
                step["slept"],
                "{about}"
            );
            assert!(seen.answers.is_empty() && seen.grants.is_empty(), "{about}");
            let sent: Vec<String> = list(&step["tokens"])
                .iter()
                .map(|token| format!("Bearer {}", token.as_str().unwrap()))
                .collect();
            assert!(sent.is_empty() || sent == seen.tokens, "{about}");
        }
    }
}

/// What a login case left behind.
fn check<T>(case: &Value, done: &Done<T>, net: &Net, folder: &Folder) {
    assert_eq!(failure(done), case["fails"], "{case}");
    let seen = net.seen();
    assert!(seen.grants.is_empty(), "{case}");
    if let Some(sent) = case.get("sent") {
        assert_eq!(json!(seen.forms), *sent, "{case}");
    }
    if let Some(kept) = case.get("kept") {
        // 1 and 1.0 are the same time.
        assert_eq!(numbers(folder.read()), numbers(kept.clone()), "{case}");
    }
}

fn numbers(mut record: Value) -> Value {
    for (_, value) in record.as_object_mut().into_iter().flatten() {
        if let Some(number) = value.as_f64() {
            *value = number.into();
        }
    }
    record
}

fn answering(grants: &Value) -> Net {
    let net = Net::default();
    net.seen().grants = list(grants);
    net
}

#[tokio::test(start_paused = true)]
async fn a_login_gives_the_token_the_case_says() {
    for case in cases("logins") {
        let (net, folder) = (answering(&case["grants"]), Folder::new());
        folder.write(&case["file"]);
        let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());

        let done = tokens.access(case["forced"] == true).await;

        check(&case, &done, &net, &folder);
        assert_eq!(
            done.unwrap_or_default(),
            case["gives"].as_str().unwrap_or(""),
            "{case}"
        );
    }
}

#[tokio::test(start_paused = true)]
async fn a_finished_login_is_saved_as_the_case_says() {
    for case in cases("exchanges") {
        let (net, folder) = (answering(&case["grants"]), Folder::new());
        folder.write(&case["file"]);
        let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());
        let file = folder.login().file;
        let meanwhile = case["meanwhile"].as_str().unwrap_or_default();
        let may_save = Box::pin(async {
            if meanwhile == "deleted" {
                fs::remove_dir_all(&folder.0).unwrap();
            }
            meanwhile != "refused"
        });
        let exchange = tokens.exchange(CODE, Until::after(MINUTE), may_save);
        let forgets = async {
            if meanwhile == "taken away" {
                while net.seen().forms.is_empty() {
                    tokio::task::yield_now().await;
                }
                assert!(forget(&file).await.is_ok());
            }
        };

        let (done, ()) = tokio::join!(exchange, forgets);

        check(&case, &done, &net, &folder);
        assert_eq!(folder.0.exists(), meanwhile != "deleted", "{case}");
    }
}

/// Whoever gives up must not keep one of the threads that wait, or many of them take all.
#[test]
fn who_stops_waiting_for_a_login_leaves_nothing_behind() {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .max_blocking_threads(1)
        .build()
        .unwrap();
    let (net, folder) = (answering(&new_tokens()), Folder::new());
    folder.write(&old_login());
    let held = fs::File::create(folder.login().file.with_file_name("token.json.lock")).unwrap();
    held.lock().unwrap();
    let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());

    runtime.block_on(async {
        let brief = Duration::from_millis(60);
        assert!(timeout(brief, tokens.access(false)).await.is_err());
        let other = tokio::task::spawn_blocking(|| ());
        let other = timeout(Duration::from_secs(5), other).await;
        held.unlock().unwrap();
        assert!(other.is_ok());
        assert_eq!(tokens.access(false).await.unwrap(), "acc-1");
    });
}

/// Whoever asked may have been told already that the outcome is not known.
#[tokio::test]
async fn no_command_is_sent_too_late_also_when_the_time_ends_while_it_connects() {
    let opens = Duration::from_millis(60);
    for (left, opens) in [(0, Duration::ZERO), (20, opens)] {
        let net = Net {
            opens,
            ..Net::default()
        };
        net.seen().answers = vec![json!({"status": 200, "json": {}})];
        let folder = Folder::new();
        folder
            .write(&json!({"access_token": "acc-0", "refresh_token": "ref-0", "expires_at": 1e11}));
        let clock = Arc::new(Clock::default());
        let client = Client::new(Arc::new(net.clone()), "/nonexistent");
        let tokens = tokens(&net, &folder, clock.clone(), &Refreshing::default());
        let api = Api::new(tokens, client, clock).until(Until::after(Duration::from_millis(left)));

        let next = api
            .request(Method::POST, Request::to("/me/player/next"))
            .await;

        assert!(next.is_err());
        assert_eq!(net.seen().asks, 0);
        assert!(api.get(Request::to("/me/player")).await.is_ok());
        assert_eq!(net.seen().asks, 1, "what changes nothing is still read");
    }
}

#[tokio::test]
async fn a_finished_login_is_not_sent_too_late() {
    let (net, folder) = (answering(&new_tokens()), Folder::new());
    folder.write(&old_login());
    let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());
    let late = Until::default();

    let done = tokens.exchange(CODE, late, Box::pin(async { true })).await;

    assert!(done.is_err());
    assert!(net.seen().forms.is_empty());
    assert_eq!(folder.read(), old_login());
}

fn mode(path: &Path) -> u32 {
    fs::symlink_metadata(path).unwrap().permissions().mode() & 0o777
}

fn old_login() -> Value {
    json!({"access_token": "acc-0", "refresh_token": "ref-0", "expires_at": 0})
}

fn new_tokens() -> Value {
    json!([{"status": 200, "json": {
        "access_token": "acc-1", "refresh_token": "ref-1", "expires_in": 3600,
    }}])
}

#[tokio::test]
async fn what_a_renewal_writes_is_private() {
    let (net, folder) = (answering(&new_tokens()), Folder::new());
    folder.write(&old_login());
    let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());

    assert_eq!(tokens.access(false).await.unwrap(), "acc-1");

    let file = folder.login().file;
    assert_eq!(mode(&file), 0o600);
    assert_eq!(mode(&file.with_file_name("token.json.lock")), 0o600);
    assert_eq!(
        fs::read_dir(&folder.0).unwrap().count(),
        2,
        "nothing else is left"
    );
}

/// A program that was killed while it saved a login leaves one beside it.
#[tokio::test]
async fn a_login_left_beside_the_file_goes_with_the_next_change() {
    for renews in [true, false] {
        let (net, folder) = (answering(&new_tokens()), Folder::new());
        folder.write(&old_login());
        let left = [".token.json.0123456789abcdef.tmp", ".token.json.k3_x9a.tmp"];
        let others = [
            ".token.json.tmp.txt",
            ".other.json.1.tmp",
            "token.json.1.tmp",
        ];
        for name in left.iter().chain(&others) {
            fs::write(folder.0.join(name), "a login").unwrap();
        }

        if renews {
            let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());
            tokens.access(false).await.unwrap();
        } else {
            forget(&folder.login().file).await.unwrap();
        }

        assert!(!left.iter().any(|name| folder.0.join(name).exists()));
        assert!(others.iter().all(|name| folder.0.join(name).exists()));
        assert_eq!(folder.login().file.exists(), renews);
    }
}

#[tokio::test]
async fn a_new_login_that_the_disk_does_not_take_is_told_and_the_older_one_stays() {
    let (net, folder) = (answering(&new_tokens()), Folder::new());
    folder.write(&old_login());
    let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());
    // The folder takes no new file. The lock is there already.
    fs::write(folder.0.join("token.json.lock"), "").unwrap();
    let rights = |mode| fs::set_permissions(&folder.0, fs::Permissions::from_mode(mode)).unwrap();
    rights(0o500);

    let done = tokens.exchange(CODE, Until::after(MINUTE), Box::pin(async { true }));
    let done = done.await;

    rights(0o700);
    let words = done.unwrap_err().words;
    assert!(
        words.contains("could not be saved (Permission denied"),
        "{words}"
    );
    assert_eq!(folder.read(), old_login());
}

/// A file others can read may have been written by them, and a link leads anywhere.
#[tokio::test]
async fn a_login_that_is_not_private_is_not_used() {
    let (net, folder) = (Net::default(), Folder::new());
    let file = folder.login().file;
    folder.write(&json!({"access_token": "a", "refresh_token": "r", "expires_at": 1e9}));
    let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());
    let unreadable = |done: Done<String>| done.unwrap_err().words.contains("can't be read");

    fs::set_permissions(&file, fs::Permissions::from_mode(0o640)).unwrap();
    assert!(unreadable(tokens.access(false).await));

    fs::set_permissions(&file, fs::Permissions::from_mode(0o600)).unwrap();
    let elsewhere = folder.0.join("elsewhere.json");
    fs::rename(&file, &elsewhere).unwrap();
    std::os::unix::fs::symlink(&elsewhere, &file).unwrap();
    assert!(unreadable(tokens.access(false).await));
}

#[tokio::test]
async fn many_at_once_renew_a_login_once() {
    let (net, folder) = (answering(&new_tokens()), Folder::new());
    folder.write(&old_login());
    let mut all = tokio::task::JoinSet::new();
    for _ in 0..8 {
        // Each as from another conversation: they share the file and nothing else.
        let tokens = tokens(&net, &folder, Arc::new(Start), &Refreshing::default());
        all.spawn(async move { tokens.access(false).await.unwrap() });
    }

    assert_eq!(all.join_all().await, vec!["acc-1"; 8]);

    assert_eq!(net.seen().forms.len(), 1);
}

/// The old refresh token stops working once Spotify gave a new one: losing that one loses the login.
#[tokio::test]
async fn a_renewal_goes_on_when_nobody_waits_for_it() {
    let folder = Folder::new();
    folder.write(&old_login());
    let net = Net {
        lasts: Duration::from_millis(200),
        ..answering(&new_tokens())
    };
    let refreshing = Refreshing::default();
    let tokens = tokens(&net, &folder, Arc::new(Start), &refreshing);
    let waits = tokio::spawn(async move { tokens.access(false).await });
    while net.seen().forms.is_empty() {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }

    waits.abort();
    assert!(waits.await.unwrap_err().is_cancelled());
    assert_eq!(folder.read()["refresh_token"], "ref-0");
    drop(refreshing.write().await);

    assert_eq!(folder.read()["refresh_token"], "ref-1");
}
