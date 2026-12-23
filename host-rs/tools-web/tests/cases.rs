//! What reading the web must do, from the cases Python is held to as well (`contracts/cases`).
//!
//! The network is this file's: what a name leads to and what a connection answers come from a case.
//! Time stands still but for what a case lets pass.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    collections::HashMap,
    fs, io,
    net::{IpAddr, SocketAddr},
    path::{Path, PathBuf},
    sync::{Arc, Mutex, atomic::AtomicUsize},
    time::{Duration, SystemTime, UNIX_EPOCH},
};

use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_tools_web::{
    Session, Web,
    address::{Target, join},
    guard::{OwnNetworks, check, is_public_text},
    page::Gate,
    wire::{Later, Opened, Secure, Wire},
};
use serde_json::{Value, json};
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _, DuplexStream, duplex},
    time::{Instant, sleep},
};

static FOLDERS: AtomicUsize = AtomicUsize::new(0);

fn cases(name: &str) -> Value {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../contracts/cases")
        .join(name);
    serde_json::from_slice(&fs::read(path).unwrap()).unwrap()
}

fn text(value: &Value) -> &str {
    value.as_str().unwrap()
}

fn list(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

/// A folder of this test's own, removed with it.
struct Folder(PathBuf);

impl Folder {
    fn new(files: &Value) -> Self {
        let number = FOLDERS.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let name = format!("jarvis-tools-web-{}-{number}", std::process::id());
        let path = std::env::temp_dir().join(name);
        fs::create_dir(&path).unwrap();
        for (name, content) in files.as_object().unwrap() {
            fs::write(path.join(name), text(content)).unwrap();
        }
        Self(path)
    }
}

impl Drop for Folder {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn addresses(of: &Value) -> Vec<IpAddr> {
    let addresses = list(of).iter();
    addresses.map(|ip| text(ip).parse().unwrap()).collect()
}

#[test]
fn only_public_addresses_are_public() {
    let guard = cases("web_guard.json");
    for address in list(&guard["public"]) {
        assert!(is_public_text(text(address)), "{address}");
    }
    for address in list(&guard["special"]) {
        assert!(!is_public_text(text(address)), "{address}");
    }
}

#[test]
fn a_destination_is_reached_or_refused() {
    let guard = cases("web_guard.json");
    let folder = Folder::new(&guard["networks"]);
    for case in list(&guard["destinations"]) {
        let port = u16::try_from(case["port"].as_u64().unwrap()).unwrap();
        let said = check(port, &addresses(&case["resolves"]), &folder.0);
        let said = said.map_or_else(|refusal| refusal.to_string(), |()| String::new());
        assert_eq!(said, text(&case["refused"]), "{}", case["about"]);
    }
}

/// Most of the forms are refused for not being public as well: this is the second line.
#[test]
fn this_pcs_own_networks_are_known_in_every_form() {
    let guard = cases("web_guard.json");
    let folder = Folder::new(&guard["networks"]);
    let own = OwnNetworks::read(&folder.0).unwrap();
    for case in list(&guard["own"]) {
        let address = text(&case["address"]);
        assert_eq!(own.hold(address.parse().unwrap()), case["own"], "{address}");
    }
}

#[test]
fn nothing_is_reached_while_this_pcs_networks_are_unknown() {
    let guard = cases("web_guard.json");
    for case in list(&guard["tables"]) {
        let folder = Folder::new(&guard["networks"]);
        for name in list(&case["missing"]) {
            fs::remove_file(folder.0.join(text(name))).unwrap();
        }
        for name in list(&case["unreadable"]) {
            fs::remove_file(folder.0.join(text(name))).unwrap();
            fs::create_dir(folder.0.join(text(name))).unwrap();
        }
        let said = check(443, &["1.1.1.1".parse().unwrap()], &folder.0);
        let said = said.map_or_else(|refusal| refusal.to_string(), |()| String::new());
        assert_eq!(said, text(&case["refused"]), "{}", case["about"]);
    }
}

#[test]
fn an_address_may_be_opened_or_not() {
    let guard = cases("web_guard.json");
    for case in list(&guard["urls"]) {
        let refused = Target::read(text(&case["url"])).err().unwrap_or_default();
        assert_eq!(refused, text(&case["refused"]), "{}", case["url"]);
    }
}

#[test]
fn a_redirect_leads_where_a_browser_goes() {
    let guard = cases("web_guard.json");
    for case in list(&guard["joins"]) {
        let joined = join(text(&case["at"]), text(&case["to"]));
        assert_eq!(joined.as_deref(), case["is"].as_str(), "{}", case["to"]);
    }
}

/// What a case's network was asked, and what it still has to answer.
#[derive(Default)]
struct Seen {
    answers: Vec<Value>,
    resolved: HashMap<String, usize>,
    connected: Vec<String>,
    offered: Vec<String>,
    asked: Vec<String>,
    cookies: Vec<String>,
    at: Vec<Instant>,
}

struct Net {
    hosts: Value,
    seen: Arc<Mutex<Seen>>,
}

impl Net {
    fn new(hosts: Value, answers: &Value) -> Self {
        let seen = Seen {
            answers: list(answers).to_vec(),
            ..Seen::default()
        };
        Self {
            hosts,
            seen: Arc::new(Mutex::new(seen)),
        }
    }
}

impl Wire for Net {
    fn resolve<'a>(&'a self, host: &'a str, _port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        Box::pin(async move {
            let Some(turns) = self.hosts.get(host) else {
                return Err(io::ErrorKind::NotFound.into());
            };
            let turns = list(turns);
            if turns.is_empty() {
                std::future::pending::<()>().await;
            }
            let mut seen = self.seen.lock().unwrap();
            let turn = seen.resolved.entry(host.to_owned()).or_default();
            let found = addresses(&turns[(*turn).min(turns.len() - 1)]);
            *turn += 1;
            Ok(found)
        })
    }

    fn open<'a>(
        &'a self,
        address: SocketAddr,
        secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        Box::pin(async move {
            let refuse = {
                let mut seen = self.seen.lock().unwrap();
                seen.connected.push(address.to_string());
                let refuse = seen.answers.first().map(|next| next["refuse"].clone());
                if refuse.as_ref().is_some_and(Value::is_string) {
                    seen.answers.remove(0);
                    seen.at.push(Instant::now());
                }
                refuse
            };
            match refuse.as_ref().and_then(Value::as_str) {
                Some("silent") => std::future::pending::<()>().await,
                Some(_) => return Err(io::ErrorKind::ConnectionRefused.into()),
                None => {}
            }
            let offered = secure.map(|to| if to.http2 { "h2" } else { "http/1.1" });
            if let Some(offered) = offered {
                self.seen.lock().unwrap().offered.push(offered.into());
            }
            let (ours, theirs) = duplex(4096);
            tokio::spawn(answer(theirs, self.seen.clone(), offered.is_some()));
            Ok(Opened {
                stream: Box::new(ours),
                http2: false,
            })
        })
    }
}

/// Answers the requests of one connection, as slowly as each answer says.
async fn answer(mut stream: DuplexStream, seen: Arc<Mutex<Seen>>, secure: bool) {
    loop {
        let mut head = Vec::new();
        while !head.ends_with(b"\r\n\r\n") {
            let Ok(byte) = stream.read_u8().await else {
                return;
            };
            head.push(byte);
        }
        let head = String::from_utf8(head).unwrap();
        let mut lines = head.trim_end().split("\r\n");
        let path = lines.next().unwrap().split(' ').nth(1).unwrap();
        let headers: HashMap<String, &str> = lines
            .map(|line| line.split_once(": ").unwrap())
            .map(|(name, value)| (name.to_lowercase(), value))
            .collect();
        let answer = {
            let mut seen = seen.lock().unwrap();
            if !secure {
                seen.offered.push(String::new());
            }
            seen.asked.push(format!("{} {path}", headers["host"]));
            let cookie = headers.get("cookie").copied().unwrap_or_default();
            seen.cookies.push(cookie.into());
            seen.at.push(Instant::now());
            if seen.answers.is_empty() {
                seen.asked
                    .push("one more than the case has answers for".into());
                return;
            }
            seen.answers.remove(0)
        };
        if say(&mut stream, &answer).await.is_err() || answer.get("raw").is_some() {
            return;
        }
        if answer["headers"]["Connection"] == "close" {
            return;
        }
    }
}

async fn say(stream: &mut DuplexStream, answer: &Value) -> io::Result<()> {
    if let Some(raw) = answer["raw"].as_str() {
        return stream.write_all(raw.as_bytes()).await;
    }
    let body = match answer["base64"].as_str() {
        Some(body) => BASE64_STANDARD.decode(body).unwrap(),
        None => answer["text"].as_str().unwrap_or_default().into(),
    };
    let repeat = answer["repeat"].as_u64().unwrap_or(1);
    let length = body.len() as u64 * repeat;
    let mut head = format!(
        "HTTP/1.1 {} X\r\nContent-Length: {length}\r\n",
        answer["status"]
    );
    for (name, value) in answer["headers"].as_object().unwrap() {
        head.push_str(&format!("{name}: {}\r\n", header(text(value))));
    }
    head.push_str("\r\n");
    let every = answer["every"].as_array();
    let (size, pause) = every.map_or((usize::MAX, 0.0), |every| {
        let size = usize::try_from(every[0].as_u64().unwrap()).unwrap();
        (size, every[1].as_f64().unwrap())
    });
    let mut left = head.into_bytes();
    let mut parts = 0;
    loop {
        while left.len() < size.min(65536) && parts < repeat {
            left.extend_from_slice(&body);
            parts += 1;
        }
        if left.is_empty() {
            return Ok(());
        }
        sleep(Duration::from_secs_f64(pause)).await;
        let rest = left.split_off(size.min(left.len()));
        stream.write_all(&left).await?;
        left = rest;
    }
}

/// A header's value; `in N seconds` is a date that far from now.
fn header(value: &str) -> String {
    let Some(ahead) = value.strip_prefix("in ") else {
        return value.to_owned();
    };
    let ahead: i64 = ahead.trim_end_matches(" seconds").parse().unwrap();
    let mut now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap();
    if now.subsec_millis() > 900 {
        // A date has whole seconds: stay clear of the next one.
        std::thread::sleep(Duration::from_millis(150));
        now = SystemTime::now().duration_since(UNIX_EPOCH).unwrap();
    }
    let at = jiff::Timestamp::from_second(i64::try_from(now.as_secs()).unwrap() + ahead).unwrap();
    jiff::fmt::rfc2822::DateTimePrinter::new()
        .timestamp_to_rfc9110_string(&at)
        .unwrap()
}

/// Refuses the listed addresses, as a caller does whose site refused earlier.
struct Listed(Vec<String>);

impl Gate for Listed {
    fn may_open<'a>(&'a self, address: &'a str) -> Later<'a, bool> {
        Box::pin(async move { !self.0.iter().any(|refused| refused == address) })
    }
}

/// What went otherwise than the cases say, all of it.
#[derive(Default)]
struct Otherwise(Vec<String>);

impl Otherwise {
    fn compare(&mut self, about: &str, found: &Value, expected: &Value) {
        if found != expected {
            self.0.push(format!("{about}: {found} is not {expected}"));
        }
    }

    /// Compares what a case expects of a result, and only that.
    fn compare_named(&mut self, about: &str, found: &Value, expected: &Value) {
        for (name, expected) in expected.as_object().unwrap() {
            if name != "took" {
                self.compare(&format!("{about}: {name}"), &found[name], expected);
            }
        }
    }

    fn time(&mut self, about: &str, took: Duration, bounds: &Value, usual: f64) {
        let (least, most) = match list(bounds) {
            [least, most] => (least.as_f64().unwrap(), most.as_f64().unwrap()),
            _ => (0.0, usual),
        };
        let took = took.as_secs_f64();
        if !(least - 0.002..=most + 0.002).contains(&took) {
            self.0
                .push(format!("{about}: {took} s is not {least} to {most} s"));
        }
    }

    fn assert_nothing(self) {
        assert!(self.0.is_empty(), "\n{}", self.0.join("\n"));
    }
}

#[tokio::test(start_paused = true)]
async fn a_read_goes_where_it_may_and_comes_back_as_it_should() {
    let networks = Folder::new(&cases("web_guard.json")["networks"]);
    let reads = cases("web_reads.json");
    let mut otherwise = Otherwise::default();
    for case in list(&reads["cases"]) {
        let about = text(&case["about"]);
        let net = Net::new(reads["hosts"].clone(), &case["answers"]);
        let seen = net.seen.clone();
        let web = Web::new(Arc::new(net), &networks.0);
        let refused = list(&case["refuse"]).iter();
        let gate = Listed(refused.map(|url| text(url).to_owned()).collect());
        let args = json!({
            "url": case["url"],
            "picture": case["picture"] == true,
            "limit": case["limit"].as_u64().unwrap_or(2_000_000),
        });
        let started = Instant::now();
        let session = Session::default();
        let said = web.call(&session, "fetch", args, &Value::Null, &gate).await;
        let said = said.unwrap();
        let took = started.elapsed();
        let mut found = if said["ok"] == true {
            let data = BASE64_STANDARD.decode(text(&said["data"])).unwrap();
            let read: String = data.iter().copied().map(char::from).collect();
            json!({"text": read, "size": data.len(), "kind": said["kind"], "at": said["url"]})
        } else {
            json!({"error": said["text"], "status": said["status"], "at": said["url"]})
        };
        let seen = seen.lock().unwrap();
        let all = list(&case["answers"]);
        let redirects = all
            .iter()
            .filter(|answer| matches!(answer["status"].as_u64(), Some(301..=303 | 307 | 308)));
        found["connected"] = json!(seen.connected);
        found["offered"] = json!(seen.offered);
        found["asked"] = json!(seen.asked);
        found["cookies"] = json!(seen.cookies);
        found["redirects"] = json!(redirects.count());
        otherwise.compare_named(about, &found, &case["expect"]);
        otherwise.time(about, took, &case["expect"]["took"], 0.0);
        otherwise.compare(about, &json!(seen.answers), &json!([]));
    }
    otherwise.assert_nothing();
}

#[tokio::test(start_paused = true)]
async fn the_reddit_archive_is_asked_no_more_than_it_allows() {
    const HOST: &str = "arctic-shift.photon-reddit.com";
    let networks = Folder::new(&cases("web_guard.json")["networks"]);
    let mut otherwise = Otherwise::default();
    for case in list(&cases("web_reddit.json")["cases"]) {
        let net = Net::new(json!({HOST: [["93.184.215.14"]]}), &Value::Null);
        let seen = net.seen.clone();
        let web = Web::new(Arc::new(net), &networks.0);
        let session = Session::default();
        for (number, step) in list(&case["steps"]).iter().enumerate() {
            let about = format!("{}, step {number}", text(&case["about"]));
            sleep(Duration::from_secs_f64(step["after"].as_f64().unwrap())).await;
            {
                let mut seen = seen.lock().unwrap();
                seen.answers = list(&step["answers"]).to_vec();
                seen.at.clear();
                seen.asked.clear();
            }
            let started = Instant::now();
            let (name, args) = if step.get("posts").is_some() {
                ("reddit_posts", json!({"ids": step["posts"]}))
            } else {
                let args = json!({"id": step["comments"], "limit": step["limit"]});
                ("reddit_comments", args)
            };
            let gate = Listed(Vec::new());
            let said = web.call(&session, name, args, &Value::Null, &gate).await;
            let said = said.unwrap();
            let took = started.elapsed();
            let mut found = json!({"found": said["found"], "error": said["text"]});
            if let Some(busy) = said["busy"].as_f64() {
                found["busy"] = json!(busy as i64);
            }
            let seen = seen.lock().unwrap();
            let asked = seen.asked.iter().map(|asked| asked.replace(HOST, ""));
            let asked: Vec<String> = asked.map(|asked| asked.trim_start().to_owned()).collect();
            otherwise.compare_named(&about, &found, &step["expect"]);
            if step.get("asked").is_some() {
                otherwise.compare(&about, &json!(asked), &step["asked"]);
            }
            otherwise.compare(&about, &json!(seen.answers), &json!([]));
            let expected = list(&step["at"]);
            otherwise.compare(&about, &json!(seen.at.len()), &json!(expected.len()));
            for (at, expected) in seen.at.iter().zip(expected) {
                otherwise.time(&about, *at - started, expected, 0.0);
            }
            otherwise.time(&about, took, &step["took"], 3.0);
        }
    }
    otherwise.assert_nothing();
}

/// The archive with `answers` for the requests that come, and what was asked of it.
fn archive(networks: &Folder, answers: Vec<Value>) -> (Asks, Arc<Mutex<Seen>>) {
    let host = "arctic-shift.photon-reddit.com";
    let net = Net::new(json!({host: [["93.184.215.14"]]}), &Value::Null);
    let seen = net.seen.clone();
    seen.lock().unwrap().answers = answers;
    let web = Web::new(Arc::new(net), &networks.0);
    (Asks(web, Session::default()), seen)
}

/// One conversation's look-ups in the archive.
struct Asks(Web, Session);

impl Asks {
    async fn ask(&self, name: &str, args: Value) -> Value {
        let gate = Listed(Vec::new());
        let said = self.0.call(&self.1, name, args, &Value::Null, &gate).await;
        said.unwrap()
    }

    async fn posts(&self, id: &str) -> Value {
        self.ask("reddit_posts", json!({"ids": [id]})).await
    }
}

fn nothing_found() -> Value {
    json!({"status": 200, "headers": {}, "text": "{\"data\": []}"})
}

fn busy_for(seconds: &str) -> Value {
    json!({"status": 429, "headers": {"x-ratelimit-reset": seconds}})
}

#[tokio::test(start_paused = true)]
async fn look_ups_side_by_side_share_the_archives_pace() {
    let networks = Folder::new(&cases("web_guard.json")["networks"]);
    let (web, seen) = archive(&networks, vec![nothing_found(); 4]);
    let started = Instant::now();
    let said = tokio::join!(
        web.posts("a"),
        web.posts("b"),
        web.posts("c"),
        web.posts("d")
    );
    for one in [said.0, said.1, said.2, said.3] {
        assert_eq!(one["ok"], true);
    }
    let at = seen.lock().unwrap().at.clone();
    let after: Vec<f64> = at.iter().map(|at| (*at - started).as_secs_f64()).collect();
    assert_eq!(after.len(), 4);
    for (number, after) in after.iter().enumerate() {
        assert!((after - 0.5 * number as f64).abs() < 0.01, "{after}");
    }
}

#[tokio::test(start_paused = true)]
async fn two_look_ups_refused_at_once_share_one_short_wait() {
    let networks = Folder::new(&cases("web_guard.json")["networks"]);
    // Both are on their way before either is refused.
    let mut slow = busy_for("1");
    slow["every"] = json!([30, 0.5]);
    let answers = vec![slow.clone(), slow, nothing_found()];
    let (web, seen) = archive(&networks, answers);
    let (one, other) = tokio::join!(web.posts("a"), web.posts("b"));
    let mut went = [one["ok"].clone(), other["ok"].clone()];
    went.sort_by_key(|ok| ok == &json!(true));
    assert_eq!(went, [json!(false), json!(true)]);
    let busy = if one["ok"] == true { other } else { one };
    assert!(busy["busy"].as_f64().is_some_and(|left| left <= 1.0));
    assert_eq!(seen.lock().unwrap().asked.len(), 3);
}

#[tokio::test(start_paused = true)]
async fn a_look_up_that_comes_during_a_short_wait_asks_nothing() {
    let networks = Folder::new(&cases("web_guard.json")["networks"]);
    let (web, seen) = archive(&networks, vec![busy_for("2"), nothing_found()]);
    let later = async {
        sleep(Duration::from_secs(1)).await;
        web.posts("b").await
    };
    let (waited, told) = tokio::join!(web.posts("a"), later);
    assert_eq!(waited["ok"], true);
    assert!(told["busy"].as_f64().is_some_and(|left| left <= 1.0));
    assert_eq!(seen.lock().unwrap().asked.len(), 2);
}

#[tokio::test(start_paused = true)]
async fn only_the_newest_threads_are_kept() {
    let networks = Folder::new(&cases("web_guard.json")["networks"]);
    let facts = fs::read(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/web.json"));
    let facts: Value = serde_json::from_slice(&facts.unwrap()).unwrap();
    let kept = facts["limits"]["reddit_kept"].as_u64().unwrap();
    let comment = r#"{"data": [{"kind": "t1", "data": {"score": 1, "body": "Good."}}]}"#;
    let answer = json!({"status": 200, "headers": {}, "text": comment});
    let (web, seen) = archive(&networks, vec![answer; 2 + usize::try_from(kept).unwrap()]);
    let read = async |id: String| {
        let said = web.ask("reddit_comments", json!({"id": id, "limit": 3}));
        assert_eq!(said.await["ok"], true);
        sleep(Duration::from_secs(1)).await;
        seen.lock().unwrap().asked.len() as u64
    };
    for number in 0..=kept {
        assert_eq!(read(format!("t{number}")).await, number + 1);
    }
    assert_eq!(read(format!("t{kept}")).await, kept + 1);
    assert_eq!(read("t0".into()).await, kept + 2);
}
