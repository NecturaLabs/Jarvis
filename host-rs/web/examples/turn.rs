//! One request answered by `engine::turn`, for the tests that hold it to Python (`tests/turn_program.py`).
//!
//! `jarvis-web` itself does not hold this code yet, so the modules are built into this program as they
//! are. The first line of the input says what is asked and what the server has. After it both sides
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
#[path = "../src/reader.rs"]
mod reader;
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
    ffi::OsString,
    io::{self, BufRead as _, Write as _},
    net::{IpAddr, SocketAddr},
    os::fd::OwnedFd,
    path::PathBuf,
    sync::{Arc, Mutex},
};

use anyhow::Context as _;
use base64::{Engine as _, prelude::BASE64_STANDARD};
use engine::{
    chat::Exchange,
    model::{Client, Served},
    sandbox::{self, Lent, Prepared},
    tools::Starts,
    transcript::Picture,
    turn::{How, Limits, Programs, Server, TurnAsked, TurnEnd, TurnEvent, Turns, Videos, turn},
    usrview::Computer,
};
use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};
use runs::inbox::{Inbox, Steer};
use serde::Deserialize;
use serde_json::{Map, Value, json};
use tokio::{
    io::{AsyncReadExt as _, AsyncWriteExt as _},
    sync::{Notify, mpsc, oneshot, watch},
};

type Object = Map<String, Value>;

#[derive(Deserialize)]
struct First {
    asked: Asked,
    server: Has,
}

#[derive(Deserialize)]
struct Asked {
    profile: PathBuf,
    workspace: PathBuf,
    request: String,
    logged: String,
    account: String,
    session: String,
    words: String,
    history: Vec<Said>,
    summary: Option<Value>,
    pictures: Vec<Sent>,
    effort: String,
    sees: bool,
    window: Option<u64>,
    resume: Option<Object>,
    goes_on: bool,
    web_state: String,
    sites: Value,
    is_owner: bool,
}

/// An exchange of the chat.
#[derive(Deserialize)]
struct Said {
    request: String,
    reply: String,
    is_stopped: bool,
    memory: Option<Object>,
}

#[derive(Deserialize)]
struct Sent {
    name: String,
    mime: String,
    data: String,
}

#[derive(Deserialize)]
struct Has {
    is_usable: bool,
    engine: Starting,
    /// The command that starts the tools, and where their modules are.
    tools: Vec<String>,
    modules: PathBuf,
    /// Whether the other side watches videos.
    watches: bool,
    model: jarvis_model::server::Told,
    served: Serves,
    shown: shown::Told,
    chat: Object,
    coding: Object,
    shell_s: u64,
    setup: Object,
    log_level: String,
    folders: [PathBuf; 4],
    /// The file with the filters that are switched on and off.
    filters: PathBuf,
}

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Starting {
    /// A stand-in for the engine, and whether a command may run.
    Command(Vec<String>, bool),
    /// The real one, with the package that opens pictures.
    Program(PathBuf, PathBuf),
}

#[derive(Deserialize)]
struct Serves {
    name: String,
    temperature: Option<f64>,
    thinking_temperature: Option<f64>,
    logit_bias: Object,
    efforts: HashMap<String, String>,
    patience_s: f64,
}

struct Here {
    is_usable: bool,
    engine: Result<Arc<Lent>, (Vec<OsString>, bool)>,
    tools: Vec<OsString>,
    modules: PathBuf,
}

impl Programs for Here {
    fn is_usable(&self) -> bool {
        self.is_usable
    }

    fn engine(&self, asked: &TurnAsked, deny: Vec<String>) -> Later<'_, anyhow::Result<Prepared>> {
        let (profile, workspace) = (asked.profile.clone(), asked.workspace.clone());
        Box::pin(async move {
            match &self.engine {
                Ok(lent) => {
                    let mut ready = lent.ready(profile, workspace, deny).await?;
                    // The scope only limits the memory, and a test has no systemd of its own.
                    let scope = ready.command.iter().position(|part| part == "--");
                    ready.command.drain(..=scope.context("no scope")?);
                    Ok(ready)
                }
                Err((command, may_run)) => Ok(Prepared {
                    command: command.clone(),
                    tmp: std::fs::File::open("/dev/null")?.into(),
                    shared: jarvis_system::folder::Private::new(&std::env::temp_dir(), "jv-eg-")?,
                    shut: engine::shut::Shut::new(&deny, &workspace)?.told(),
                    may_run: *may_run,
                }),
            }
        })
    }

    fn tools(&self, _asked: &TurnAsked, said: OwnedFd) -> Starts {
        let command = self.tools.clone();
        Box::new(move || Box::pin(async move { sandbox::start(&command, None, said).await }))
    }

    fn modules(&self) -> Option<PathBuf> {
        Some(self.modules.clone())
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
        say(&json!({"say": "want"}));
    }

    fn turn(&self) -> Later<'_, ()> {
        Box::pin(self.turns.notified())
    }

    fn leaves(&self) {
        say(&json!({"say": "leaves"}));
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

/// Has the other side watch videos.
struct Page;

/// Who waits for an answer about a video. There is one at a time.
static WATCHES: Mutex<Option<oneshot::Sender<Object>>> = Mutex::new(None);

impl Videos for Page {
    fn watch(&self, call: Value, _workspace: PathBuf) -> Later<'static, Object> {
        let (answers, answer) = oneshot::channel();
        if let Ok(mut watches) = WATCHES.lock() {
            *watches = Some(answers);
        }
        say(&json!({"say": "watch", "call": call}));
        Box::pin(async { answer.await.unwrap_or_default() })
    }
}

type Kept = Arc<Mutex<Option<oneshot::Sender<()>>>>;

/// Does what the other side says until it is gone, which is a stop, too.
fn hears(line: &Line, kept: &Kept, inbox: &Inbox, stop: &watch::Sender<bool>) {
    for said in std::io::stdin().lock().lines() {
        let said = said.unwrap_or_default();
        let said: Value = serde_json::from_str(&said).unwrap_or_default();
        match said["say"].as_str() {
            Some("turn") => line.turns.notify_one(),
            Some("ahead") => {
                let count = said["count"]
                    .as_u64()
                    .and_then(|it| usize::try_from(it).ok());
                line.ahead.send_replace(count);
            }
            Some("kept") => {
                let waits = kept.lock().ok().and_then(|mut kept| kept.take());
                let _ = waits.map(|waits| waits.send(()));
            }
            Some("stop") => {
                stop.send_replace(true); // What it has done until then is still kept.
            }
            Some("steer") => {
                let words = said["text"].as_str().unwrap_or_default();
                inbox.add(Steer {
                    id: words.to_owned(),
                    text: words.to_owned(),
                });
            }
            Some("watched") => {
                let answers = WATCHES.lock().ok().and_then(|mut it| it.take());
                let answer = said["answer"].as_object().cloned().unwrap_or_default();
                let _ = answers.map(|answers| answers.send(answer));
            }
            _ => break,
        }
    }
    stop.send_replace(true);
}

fn tell(event: TurnEvent, kept: &Kept) {
    let (kind, value) = match event {
        TurnEvent::Step(step) => ("step", step.into()),
        TurnEvent::Context(reading) => ("context", reading.into()),
        TurnEvent::Compacted(sizes) => ("compacted", sizes.into()),
        TurnEvent::Todos(rows) => ("todos", rows.into()),
        TurnEvent::Steered(count) => ("steered", count.into()),
        TurnEvent::ModelWait(ahead) => ("model_wait", ahead.into()),
        TurnEvent::Checkpoint(state, waits) => {
            if let Ok(mut kept) = kept.lock() {
                *kept = Some(waits);
            }
            return say(&json!({"say": "checkpoint", "state": state}));
        }
        TurnEvent::Spent(spent) => {
            let counts = [spent.prompt, spent.completion, spent.cached];
            ("spent", json!(counts))
        }
        TurnEvent::Picture(picture) => {
            let data = BASE64_STANDARD.encode(picture.data);
            ("picture", json!([data, picture.caption]))
        }
    };
    say(&json!({"say": "event", "kind": kind, "value": value}));
}

fn end(end: TurnEnd) -> Value {
    let mut said = match end.how {
        How::Reply(reply) => json!({
            "say": "end",
            "end": "reply",
            "text": reply.text,
            "memory": reply.memory,
            "summary": reply.summary,
            "stats": reply.stats,
            "site_change": reply.site_change,
        }),
        How::Stopped { memory } => json!({"say": "end", "end": "stopped", "memory": memory}),
        How::Failed { why, memory } => {
            let why = format!("{why:?}").to_lowercase();
            json!({"say": "end", "end": why, "memory": memory})
        }
    };
    said["web_state"] = end.web_state.into();
    said
}

fn asked(asked: Asked) -> anyhow::Result<TurnAsked> {
    let history = asked.history.into_iter().map(|said| Exchange {
        request: said.request,
        reply: said.reply,
        is_stopped: said.is_stopped,
        memory: said.memory,
    });
    let pictures = asked.pictures.into_iter().map(|sent| {
        Ok(Picture {
            name: sent.name,
            mime: sent.mime,
            data: BASE64_STANDARD.decode(sent.data)?,
        })
    });
    Ok(TurnAsked {
        profile: asked.profile,
        workspace: asked.workspace,
        held: Arc::new(()),
        request: asked.request,
        logged: asked.logged,
        account: asked.account,
        session: asked.session,
        words: asked.words,
        history: history.collect(),
        summary: asked.summary,
        pictures: pictures.collect::<anyhow::Result<_>>()?,
        effort: asked.effort,
        sees: asked.sees,
        window: asked.window,
        resume: asked.resume,
        goes_on: asked.goes_on,
        web_state: asked.web_state,
        sites: asked.sites,
        is_owner: asked.is_owner,
    })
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

fn parts(command: Vec<String>) -> Vec<OsString> {
    command.into_iter().map(Into::into).collect()
}

fn server(has: Has) -> anyhow::Result<Server> {
    let [home, config, state, data] = has.folders;
    let engine = match has.engine {
        Starting::Command(command, may_run) => Err((parts(command), may_run)),
        Starting::Program(engine, pillow) => Ok(Arc::new(Lent {
            engine,
            pillow,
            computer: Computer {
                usr: "/usr".into(),
                records: "/var/lib/pacman/local".into(),
                extra: Vec::new(),
                rea: None,
            },
            view: Default::default(),
            scratch: Default::default(),
        })),
    };
    let model = jarvis_model::server::Model::try_from(has.model);
    let model = model.ok().context("no model")?;
    let served = Served {
        name: has.served.name,
        temperature: has.served.temperature,
        thinking_temperature: has.served.thinking_temperature,
        logit_bias: has.served.logit_bias,
        efforts: has.served.efforts,
        patience_s: has.served.patience_s,
        is_remote: false,
    };
    Ok(Server {
        programs: Arc::new(Here {
            is_usable: has.is_usable,
            engine,
            tools: parts(has.tools),
            modules: has.modules,
        }),
        model: Arc::new(Client::new(Arc::new(model), served, Box::new(|_| false))),
        described: Default::default(),
        limits: Limits {
            chat: has.chat,
            coding: has.coding,
            shell_s: has.shell_s,
        },
        shown: Arc::new(shown::Shown::new(has.shown)?),
        folders: jarvis_settings::folders::Folders {
            home,
            config,
            state,
            data,
        },
        setup: has.setup,
        videos: has.watches.then(|| Arc::new(Page) as Arc<dyn Videos>),
        log_level: has.log_level,
        wire: Arc::new(Sites::named()?),
        networks: "/proc/net".into(),
        filters: has.filters,
    })
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    let mut first = String::new();
    std::io::stdin().lock().read_line(&mut first)?;
    let first: First = serde_json::from_str(&first)?;
    let (server, asked) = (server(first.server)?, asked(first.asked)?);
    let (line, kept) = (Arc::new(Line::default()), Kept::default());
    let (stop, stopped) = watch::channel(false);
    let inbox = Arc::new(Inbox::default());
    let (hears_line, hears_kept, hears_inbox) = (line.clone(), kept.clone(), inbox.clone());
    // It waits for input to the end, so it is no task of the runtime.
    std::thread::spawn(move || hears(&hears_line, &hears_kept, &hears_inbox, &stop));
    let (events, mut told) = mpsc::channel(8);
    let tells = tokio::spawn(async move {
        while let Some(event) = told.recv().await {
            tell(event, &kept);
        }
    });
    let ended = turn(&server, asked, events, line, &inbox, stopped).await;
    tells.await?;
    say(&end(ended));
    std::process::exit(0) // The thread that listens never ends by itself.
}
