//! One request answered by `engine::turn`, for the tests that hold it to Python (`tests/turn_program.py`) and
//! for the benchmarks (`tools/web_turn.py`).
//!
//! The modules of `jarvis-web` are built into this program as they are. The first line of the input says what is asked and what the server has. After it both sides
//! write lines of JSON, each with a `say`, as `runs/turn.rs` does with the Python server.
#![allow(
    dead_code,
    unfulfilled_lint_expectations,
    reason = "only a part of the server runs here"
)]

#[path = "../src/api/mod.rs"]
mod api;
#[path = "../src/door.rs"]
mod door;
#[path = "../src/engine/mod.rs"]
mod engine;
#[path = "../src/files.rs"]
mod files;
#[path = "../src/hardware.rs"]
mod hardware;
#[path = "../src/head.rs"]
mod head;
#[path = "../src/link.rs"]
mod link;
#[path = "../src/pages/mod.rs"]
mod pages;
#[path = "../src/plain.rs"]
mod plain;
#[path = "../src/query.rs"]
mod query;
#[path = "../src/quic.rs"]
mod quic;
#[path = "../src/release/mod.rs"]
mod release;
#[path = "../src/runs/mod.rs"]
mod runs;
#[path = "../src/shown.rs"]
mod shown;
#[path = "../src/socket.rs"]
mod socket;
#[path = "../src/speech/mod.rs"]
mod speech;
#[path = "../src/store/mod.rs"]
mod store;
#[path = "../src/streams.rs"]
mod streams;
#[path = "../src/tls.rs"]
mod tls;
#[path = "../src/told.rs"]
mod told;
#[path = "../src/words.rs"]
mod words;
#[path = "../src/workspace/mod.rs"]
mod workspace;

use std::{
    collections::HashMap,
    io::{self, BufRead as _, Write as _},
    net::{IpAddr, SocketAddr},
    path::PathBuf,
    sync::Arc,
};

use engine::turn::Turns;
use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};
use runs::{
    engine::{Asked, Engines},
    inbox::{Inbox, Steer},
    line::Stop,
};
use serde::Deserialize;
use serde_json::{Map, Value, value::RawValue};
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _},
    sync::{Notify, mpsc, watch},
};

#[derive(Deserialize)]
struct First {
    asked: Asked,
    server: Box<RawValue>,
}

/// In place of a request: asks only how its tools are started, for who starts them in their place.
#[derive(Deserialize)]
struct ToolsOf {
    profile: PathBuf,
    workspace: PathBuf,
    toolbox: engine::toolbox::Toolbox,
}

impl ToolsOf {
    /// The command, without the scope that limits the memory.
    fn command(&self) -> io::Result<Vec<String>> {
        let computer = engine::usrview::Computer {
            usr: "/usr".into(),
            records: "/var/lib/pacman/local".into(),
            extra: vec![self.toolbox.python.clone()],
            rea: None,
        };
        let view = engine::usrview::View::default();
        let nothing = self.profile.join("no-apps");
        let (profile, files) = (&self.profile, &self.workspace);
        let whole = self
            .toolbox
            .command(profile, files, &nothing, "", &computer, &view)?;
        let words = whole.iter().map(|word| word.to_string_lossy().into_owned());
        let after = words.skip_while(|word| word != "--").skip(1);
        Ok(after.collect())
    }
}

fn say(what: &Value) {
    let mut out = std::io::stdout().lock();
    // Whoever started this is gone: the end of its lines stops the request.
    let _ = writeln!(out, "{what}").and_then(|()| out.flush());
}

/// The line for the model, which the other side keeps.
#[derive(Default)]
struct Line {
    turns: Notify,
    ahead: watch::Sender<Option<usize>>,
}

impl engine::calls::Turns for Line {
    fn want(&self) {
        say(&serde_json::json!({"say": "want"}));
    }

    fn turn(&self) -> Later<'_, ()> {
        Box::pin(self.turns.notified())
    }

    fn leaves(&self) {
        say(&serde_json::json!({"say": "leaves"}));
    }
}

impl Turns for Line {
    fn ahead(&self, told: Option<usize>) -> Later<'_, usize> {
        let mut ahead = self.ahead.subscribe();
        Box::pin(async move {
            loop {
                let now = *ahead.borrow_and_update();
                if let Some(now) = now.filter(|now| Some(*now) != told) {
                    return now;
                }
                if ahead.changed().await.is_err() {
                    std::future::pending::<()>().await;
                }
            }
        })
    }
}

/// What an address answers: its status, headers and text, after so many seconds.
type Told = (u16, HashMap<String, String>, String, f64);

/// The addresses that a test names. No other is reached from one.
struct Sites(Arc<HashMap<String, Told>>);

impl Sites {
    fn named() -> anyhow::Result<Self> {
        let named = std::env::var("JARVIS_TURN_SITES").unwrap_or_else(|_| "{}".to_owned());
        Ok(Self(Arc::new(serde_json::from_str(&named)?)))
    }
}

impl Wire for Sites {
    fn resolve<'a>(&'a self, host: &'a str, _port: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
        let site = format!("http://{host}/");
        let is_there = self.0.keys().any(|address| address.starts_with(&site));
        Box::pin(async move {
            if is_there {
                Ok(vec![[93, 184, 215, 14].into()])
            } else {
                Err(io::ErrorKind::HostUnreachable.into())
            }
        })
    }

    fn open<'a>(
        &'a self,
        _address: SocketAddr,
        _secure: Option<Secure<'a>>,
    ) -> Later<'a, io::Result<Opened>> {
        let (ours, theirs) = tokio::io::duplex(1 << 16);
        tokio::spawn(answer(theirs, self.0.clone()));
        let stream = Box::new(ours);
        Box::pin(async {
            Ok(Opened {
                stream,
                http2: false,
            })
        })
    }
}

/// No account's traffic is counted here.
struct Free;

impl engine::meter::Books for Free {
    fn carried(&self, _profile: &str, _up: i64, _down: i64) -> anyhow::Result<Option<String>> {
        Ok(None)
    }
}

/// Answers one question.
async fn answer(
    mut stream: tokio::io::DuplexStream,
    sites: Arc<HashMap<String, Told>>,
) -> io::Result<()> {
    let mut head = Vec::new();
    while !head.ends_with(b"\r\n\r\n") {
        head.push(stream.read_u8().await?);
    }
    let head = String::from_utf8_lossy(&head).into_owned();
    let path = head.split(' ').nth(1).unwrap_or_default();
    let mut lines = head.lines().filter_map(|line| line.split_once(": "));
    let host = lines.find(|(name, _)| name.eq_ignore_ascii_case("host"));
    let address = format!("http://{}{path}", host.map_or("", |(_, host)| host));
    let nothing = (404, HashMap::new(), String::new(), 0.0);
    let (status, headers, text, seconds) = sites.get(&address).unwrap_or(&nothing);
    tokio::time::sleep(std::time::Duration::from_secs_f64(*seconds)).await;
    let mut said = format!("HTTP/1.1 {status} X\r\nContent-Length: {}\r\n", text.len());
    for (name, value) in headers {
        said += &format!("{name}: {value}\r\n");
    }
    let said = format!("{said}Connection: close\r\n\r\n{text}");
    stream.write_all(said.as_bytes()).await
}

/// Something the other side says that the request must hear.
enum Said {
    Stop,
    /// Whoever asked is gone, and keeps nothing any more.
    Gone,
    Kept,
    Watched(Map<String, Value>),
}

/// Reads what the other side says until it is gone.
fn hears(line: &Line, inbox: &Inbox, said: &mpsc::UnboundedSender<Said>) {
    for words in std::io::stdin().lock().lines() {
        let mut words: Value = serde_json::from_str(&words.unwrap_or_default()).unwrap_or_default();
        match words["say"].as_str() {
            Some("turn") => line.turns.notify_one(),
            Some("ahead") => {
                let count = words["count"].as_u64();
                let count = count.and_then(|it| usize::try_from(it).ok());
                line.ahead.send_replace(count);
            }
            Some("took") => drop(said.send(Said::Kept)),
            Some("stop") => drop(said.send(Said::Stop)), // What it has done until then is still kept.
            Some("steer") => {
                let words = words["text"].as_str().unwrap_or_default();
                inbox.add(Steer {
                    id: words.to_owned(),
                    text: words.to_owned(),
                });
            }
            Some("watched") => {
                let answer = words["answer"].as_object_mut().map(std::mem::take);
                drop(said.send(Said::Watched(answer.unwrap_or_default())));
            }
            _ => break,
        }
    }
    drop(said.send(Said::Gone));
}

/// Raised when the lines change their form, here and in `tools/turn_line.py`.
const PROTOCOL: u32 = 1;

fn main() -> anyhow::Result<std::process::ExitCode> {
    let (version, sources) = (env!("CARGO_PKG_VERSION"), env!("JARVIS_SOURCES"));
    match jarvis_program::begin("jarvis-turn", version, PROTOCOL, sources) {
        Some(done) => Ok(done),
        None => answers(),
    }
}

#[tokio::main]
async fn answers() -> anyhow::Result<std::process::ExitCode> {
    let mut first = String::new();
    std::io::stdin().lock().read_line(&mut first)?;
    if let Ok(asked) = serde_json::from_str::<ToolsOf>(&first) {
        say(&serde_json::json!({"say": "tools", "command": asked.command()?}));
        return Ok(std::process::ExitCode::SUCCESS);
    }
    let first: First = serde_json::from_str(&first)?;
    let engines = Engines::new(
        Arc::new(Sites::named()?),
        Arc::new(|_| Ok(true)),
        Arc::new(Free),
    );
    let server = engines.server(&first.server)?;
    let line = Arc::new(Line::default());
    let inbox = Arc::new(Inbox::default());
    let (tells, mut said) = mpsc::unbounded_channel();
    let (hears_line, hears_inbox) = (line.clone(), inbox.clone());
    // It waits for input to the end, so it is no task of the runtime.
    std::thread::spawn(move || hears(&hears_line, &hears_inbox, &tells));
    let mut engaged = engines.engage(server, first.asked, line, &inbox, Stop::default())?;
    loop {
        tokio::select! {
            biased;
            Some(said) = said.recv() => match said {
                Said::Stop => engaged.stop(),
                Said::Gone => break, // The server drops a request, too, whose worker is gone.
                Said::Kept => {
                    engaged.saved();
                    engaged.kept();
                }
                Said::Watched(answer) => engaged.watched(answer),
            },
            told = engaged.next() => match told {
                Some(told) => say(&told),
                None => break,
            },
        }
    }
    drop(engaged); // Its sandboxes end with it.
    std::process::exit(0) // The thread that listens never ends by itself.
}
