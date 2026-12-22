//! The private socket to Python: one JSON object per line each way.
//!
//! Python says `hello` with the versions it speaks, then sends each `tool_call`. A call is answered by
//! a `tool_result` with the same `id`, whose `result` is null when this program does not take the call
//! and empty when it failed inside. Python must then find its own. Before a redirect is followed, `redirect` asks Python, which knows the
//! sites that refused. The fields follow the engine's messages (`cli-rs/process`). At the end of its input
//! the program ends.

use std::{
    collections::HashMap,
    io,
    os::fd::AsFd as _,
    os::unix::net::UnixStream as StdUnixStream,
    path::{Path, PathBuf},
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Instant,
};

use anyhow::Context as _;
use jarvis_program::log::{Event, Level, Outcome};
use jarvis_tools_web::{
    Session, Web,
    page::Gate,
    wire::{Later, Wire},
};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncReadExt as _, AsyncWriteExt as _, BufReader},
    net::{UnixStream, unix::OwnedReadHalf},
    sync::{Semaphore, mpsc, oneshot},
    task::{AbortHandle, JoinError},
};

/// Both ends must speak the same one: raise it with `PROTOCOL` in `jarvis_host/toolprogram.py`.
pub const PROTOCOL: u32 = 1;
/// The longest line Python may send: a query and an address are far shorter.
const LONGEST_LINE: u64 = 256 * 1024;
/// Calls that run side by side. More wait for their turn.
const AT_ONCE: usize = 32;

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum Said {
    Hello {
        versions: Vec<u32>,
        certificates: PathBuf,
        /// The least severe lines to log, as Python logs.
        log_level: String,
    },
    ToolCall {
        request: String,
        id: String,
        name: String,
        args: Value,
        session: String,
        #[serde(default)]
        setting: Value,
    },
    /// Python's answer to a `redirect`.
    Redirect {
        id: String,
        go: bool,
    },
    Cancel {
        id: String,
    },
    /// The conversation is over: its cookies and what it read go.
    Forget {
        session: String,
    },
}

/// Runs until Python closes the socket. `connect` makes the network, given Python's certificate
/// authorities, and `networks` is where Linux lists this PC's own.
pub fn serve(
    networks: &str,
    connect: impl FnOnce(&Path) -> anyhow::Result<Arc<dyn Wire>>,
) -> anyhow::Result<()> {
    let socket = StdUnixStream::from(io::stdin().as_fd().try_clone_to_owned()?);
    socket
        .set_nonblocking(true)
        .and_then(|()| socket.peer_addr())
        .context("Jarvis starts this program, with a socket to it")?;
    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?
        .block_on(run(socket, networks, connect))
}

async fn run(
    socket: StdUnixStream,
    networks: &str,
    connect: impl FnOnce(&Path) -> anyhow::Result<Arc<dyn Wire>>,
) -> anyhow::Result<()> {
    let (read, mut write) = UnixStream::from_std(socket)?.into_split();
    let mut read = BufReader::new(read);
    let Some(Said::Hello {
        versions,
        certificates,
        log_level,
    }) = next(&mut read).await?
    else {
        anyhow::bail!("no hello");
    };
    anyhow::ensure!(
        versions.contains(&PROTOCOL),
        "Jarvis speaks another protocol, so build this program again"
    );
    let web = Web::new(connect(&certificates)?, networks);
    let (say, mut lines) = mpsc::unbounded_channel::<Value>();
    tokio::spawn(async move {
        while let Some(line) = lines.recv().await {
            let mut line = line.to_string();
            line.push('\n');
            if write.write_all(line.as_bytes()).await.is_err() {
                return; // Python is gone, and the end of the input says so
            }
        }
    });
    let hello = json!({
        "type": "hello",
        "version": PROTOCOL,
        "program": env!("CARGO_PKG_VERSION"),
    });
    say.send(hello)?;
    jarvis_program::ready(env!("CARGO_PKG_VERSION"), &log_level);
    let program = Arc::new(Program {
        web,
        say,
        turns: Semaphore::new(AT_ONCE),
        sessions: Mutex::default(),
        running: Mutex::default(),
        redirects: Mutex::default(),
    });
    while let Some(said) = next(&mut read).await? {
        program.take(said);
    }
    Ok(())
}

async fn next(read: &mut BufReader<OwnedReadHalf>) -> anyhow::Result<Option<Said>> {
    let mut line = Vec::new();
    let size = read.take(LONGEST_LINE).read_until(b'\n', &mut line).await?;
    if size == 0 {
        return Ok(None);
    }
    anyhow::ensure!(line.ends_with(b"\n"), "a line without an end");
    // The line itself may hold what the owner asked, so it is not repeated.
    serde_json::from_slice(&line)
        .map(Some)
        .map_err(|_| anyhow::anyhow!("unknown or malformed message"))
}

struct Program {
    web: Web,
    say: mpsc::UnboundedSender<Value>,
    turns: Semaphore,
    sessions: Mutex<HashMap<String, Arc<Session>>>,
    running: Mutex<HashMap<String, AbortHandle>>,
    redirects: Mutex<HashMap<String, oneshot::Sender<bool>>>,
}

struct Call {
    request: String,
    id: String,
    name: String,
    args: Value,
    setting: Value,
    session: Arc<Session>,
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Program {
    fn take(self: &Arc<Self>, said: Said) {
        match said {
            Said::Hello { .. } => {}
            Said::ToolCall {
                request,
                id,
                name,
                args,
                session,
                setting,
            } => {
                let session = lock(&self.sessions).entry(session).or_default().clone();
                self.start(Call {
                    request,
                    id,
                    name,
                    args,
                    setting,
                    session,
                });
            }
            Said::Redirect { id, go } => {
                if let Some(waiting) = lock(&self.redirects).remove(&id) {
                    let _ = waiting.send(go);
                }
            }
            Said::Cancel { id } => {
                lock(&self.redirects).remove(&id);
                if let Some(running) = lock(&self.running).remove(&id) {
                    running.abort();
                }
            }
            Said::Forget { session } => {
                lock(&self.sessions).remove(&session);
            }
        }
    }

    fn start(self: &Arc<Self>, call: Call) {
        let (request, id) = (call.request.clone(), call.id.clone());
        let mut told = Told::new(&call.request, &call.name);
        let mut running = lock(&self.running);
        let program = self.clone();
        let work = tokio::spawn(async move { program.answer(call).await });
        running.insert(id.clone(), work.abort_handle());
        drop(running);
        let program = self.clone();
        tokio::spawn(async move {
            // An empty result: the call failed inside after it may have asked the network, so Python
            // counts it as one this program had. One that was cancelled is not waited for.
            let result = work.await;
            told.ended(&result);
            let result = result.unwrap_or_else(|_| json!({}));
            if lock(&program.running).remove(&id).is_some() {
                let said = json!({
                    "type": "tool_result",
                    "request": request,
                    "id": id,
                    "result": result,
                });
                let _ = program.say.send(said);
            }
        });
    }

    async fn answer(self: Arc<Self>, call: Call) -> Value {
        let Ok(_turn) = self.turns.acquire().await else {
            return Value::Null;
        };
        let asks = Asks {
            program: &self,
            request: &call.request,
            id: &call.id,
        };
        let answered = self
            .web
            .call(&call.session, &call.name, call.args, &call.setting, &asks);
        answered.await.unwrap_or(Value::Null)
    }
}

/// A call, for its one line in the log: which tool, how it ended, and never what it was asked.
struct Told {
    request: String,
    tool: String,
    began: Instant,
}

impl Told {
    fn new(request: &str, tool: &str) -> Self {
        Self {
            request: request.to_owned(),
            tool: tool.to_owned(),
            began: Instant::now(),
        }
    }

    fn ended(&mut self, result: &Result<Value, JoinError>) {
        let (level, outcome, error) = match result {
            // Python answers it: this program lacks the tool or its data, or cannot read the call.
            Ok(Value::Null) => (Level::Info, Outcome::Refused, "left-to-python"),
            Ok(result) if result["ok"] == true => (Level::Info, Outcome::Ok, ""),
            Ok(_) => (Level::Info, Outcome::Failed, ""),
            Err(error) if error.is_cancelled() => (Level::Info, Outcome::Stopped, ""),
            Err(_) => (Level::Error, Outcome::Failed, "panicked"),
        };
        let mut line = Event::new(level, "tools.call.ended", "The tool program did a call")
            .request(&self.request)
            .code("tool", &self.tool)
            .outcome(outcome)
            .took(self.began.elapsed());
        if !error.is_empty() {
            line = line.error(error);
        }
        if let Ok(result) = result {
            // The status a site answered with, how much a search found, and that the archive is busy.
            if let Some(status) = result["status"].as_u64() {
                line = line.count("status", status);
            }
            if let Some(found) = result["found"].as_array() {
                line = line.count("found", found.len() as u64);
            }
            if result["busy"] == true {
                line = line.flag("busy", true);
            }
        }
        line.write();
    }
}

/// Asks Python whether a redirect may be followed.
struct Asks<'a> {
    program: &'a Program,
    request: &'a str,
    id: &'a str,
}

impl Gate for Asks<'_> {
    fn may_open<'a>(&'a self, address: &'a str) -> Later<'a, bool> {
        Box::pin(async move {
            let (answer, waiting) = oneshot::channel();
            lock(&self.program.redirects).insert(self.id.to_owned(), answer);
            let asked = json!({
                "type": "redirect",
                "request": self.request,
                "id": self.id,
                "url": address,
            });
            self.program.say.send(asked).is_ok() && waiting.await.unwrap_or(false)
        })
    }
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::net::{IpAddr, SocketAddr};

    use jarvis_tools_web::wire::{Opened, Secure};

    use super::*;

    struct Fails;

    impl Wire for Fails {
        fn resolve<'a>(&'a self, _: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
            Box::pin(async { panic!("made to fail") })
        }

        fn open<'a>(
            &'a self,
            _: SocketAddr,
            _: Option<Secure<'a>>,
        ) -> Later<'a, io::Result<Opened>> {
            Box::pin(async { Err(io::ErrorKind::Other.into()) })
        }
    }

    async fn result_of(name: &str, args: Value) -> Value {
        let (say, mut lines) = mpsc::unbounded_channel();
        let program = Arc::new(Program {
            web: Web::new(Arc::new(Fails), "/nonexistent"),
            say,
            turns: Semaphore::new(AT_ONCE),
            sessions: Mutex::default(),
            running: Mutex::default(),
            redirects: Mutex::default(),
        });
        program.take(Said::ToolCall {
            request: "0f3c5a7e".into(),
            id: "1".into(),
            name: name.into(),
            args,
            session: "s".into(),
            setting: Value::Null,
        });
        lines.recv().await.unwrap()["result"].take()
    }

    /// Python holds a site to its pauses after the first, and not after the second.
    #[tokio::test]
    async fn a_call_that_failed_inside_is_told_from_one_that_was_not_taken() {
        let args = json!({"url": "http://public.example/", "limit": 10});
        assert_eq!(result_of("fetch", args).await, json!({}));
        assert_eq!(result_of("no such call", json!({})).await, Value::Null);
    }

    const SAYS: &str = "JARVIS_TEST_SAYS";

    /// A child process does the calls, since what is logged goes to the whole process's output.
    #[tokio::test]
    async fn each_call_has_a_line_that_says_how_it_ended_and_not_what_it_asked() {
        if std::env::var_os(SAYS).is_some() {
            let args = json!({"url": "http://secret-plan.example/", "limit": 10});
            result_of("fetch", args).await;
            result_of("no such call", json!({"query": "secret-plan"})).await;
            return;
        }
        let name = "tests::each_call_has_a_line_that_says_how_it_ended_and_not_what_it_asked";
        let child = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", name, "--nocapture"])
            .env(SAYS, "1")
            .output()
            .unwrap();
        let said = String::from_utf8(child.stderr).unwrap();
        assert!(!said.contains("secret-plan"), "{said}");
        let lines: Vec<Value> = said
            .lines()
            .filter_map(|line| serde_json::from_str(line).ok())
            .collect();
        let ended: Vec<_> = lines
            .iter()
            .filter(|line| line["event"] == "tools.call.ended")
            .map(|line| {
                let codes = ["request", "tool", "outcome", "error"];
                codes.map(|name| line[name].as_str().unwrap_or_default())
            })
            .collect();
        assert_eq!(
            ended,
            [
                ["0f3c5a7e", "fetch", "failed", "panicked"],
                ["0f3c5a7e", "not-a-code", "refused", "left-to-python"],
            ]
        );
    }
}
