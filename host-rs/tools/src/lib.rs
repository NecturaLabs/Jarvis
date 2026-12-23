//! The private socket to Python: one JSON object per line each way.
//!
//! Python says `hello` with the versions it speaks, then sends each `tool_call`. A call is answered by
//! a `tool_result` with the same `id`, whose `result` is null when this program does not take the call
//! and empty when it failed inside. Python must then find its own. A call under way may ask Python back:
//! `redirect`, before a redirect is followed, as Python knows the sites that refused, and `sounds`, how
//! names sound, as Python has the phonemizer. `save` asks whether a new login may still be saved, right
//! before it is. `hear` asks what is said in a piece of sound and `show`
//! hands over a picture for the model; both name a file. `own` is what a switch of Jarvis's mode asks of
//! the process that has it: whether it is busy, and to hold its own mark again; it also tells what goes
//! into the audit log, which is not answered. `keep` tells it what later calls are held to,
//! in case this program ends before the call does, and `started` that a long one has begun. `look_up`
//! is what a look-up asks, with a number of its own as many are asked at once. The fields
//! follow the engine's messages (`cli-rs/process`). `stop` asks a call to end what it started and
//! answer; `cancel` says that nobody waits for it. A line that cannot be read is answered with a
//! `tool_result` that has an `error`, and ends nothing. At the end of its input the program ends, once
//! every login being refreshed is saved and every sandbox is gone. No signal but a kill ends it earlier.
//!
//! A `hello` with an `agent` makes this program the one that works out the requests of the voice service.
//! What follows is `jarvis_agent::voice`'s.

use std::{
    collections::HashMap,
    io::{self, Read as _, Write as _},
    os::fd::{AsFd as _, OwnedFd},
    os::unix::net::UnixStream as StdUnixStream,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicU64, Ordering},
    },
};

mod ended;

use anyhow::Context as _;
use ended::Told;
use jarvis_agent::voice;
use jarvis_program::log::{Event, Level};
use jarvis_system::scope::Stop;
use jarvis_toolbox::{Call, Canceller, Toolbox, lookups, switching};
pub use jarvis_toolbox::{Place, helped};
use jarvis_tools_media::Piece;
use jarvis_tools_spotify::Memory;
use jarvis_tools_web::{
    page::Gate,
    wire::{Later, Wire},
};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncReadExt as _, AsyncWriteExt as _, BufReader},
    net::{UnixStream, unix::OwnedReadHalf},
    signal::unix::{Signal, SignalKind, signal},
    sync::{mpsc, oneshot},
    task::JoinSet,
};

/// Both ends must speak the same one: raise it in `contracts/doctor.json`, too.
pub const PROTOCOL: u32 = 7;
/// The longest line Python may send, so that no more is ever held: what the gate is asked, with the
/// million characters a request keeps of what it read. Each may stand there twice, with six bytes in
/// JSON. As `LONGEST_LINE` in `jarvis_host/rustgate.py`; Python sends no other call as long.
const LONGEST_LINE: u64 = 16 * 1024 * 1024;
const LONGEST_HELLO: usize = 64 * 1024;
/// Characters of a name, and names, that Python is asked to say at once. It reads no more of a name,
/// and its answer must fit a line.
const LONGEST_NAME: usize = NAMES.at("characters").whole();
const NAMES_AT_ONCE: usize = NAMES.at("names").whole();
const NAMES: jarvis_contracts::Json = jarvis_contracts::LIMITS.at("names_heard");

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum Said {
    ToolCall {
        request: String,
        id: String,
        name: String,
        args: Value,
        session: String,
        #[serde(default)]
        setting: Value,
        /// Its request had ended before the call was made.
        #[serde(default)]
        stopped: bool,
    },
    /// Python's answer to a `redirect`.
    Redirect {
        id: String,
        go: bool,
    },
    /// Python's answer to a `sounds`.
    Sounds {
        id: String,
        sounds: Vec<String>,
    },
    /// Python's answer to a `save`.
    Save {
        id: String,
        go: bool,
    },
    /// Python's answer to a `hear`: nothing when the words could not be found out.
    Hear {
        id: String,
        words: Option<String>,
    },
    /// Python's answer to a `show`.
    Show {
        id: String,
        ok: bool,
    },
    /// Python's answer to an `own`.
    Own {
        id: String,
        go: bool,
    },
    /// Python's answer to one question of a `look_up`.
    LookUp {
        id: String,
        ask: u64,
        said: Value,
    },
    Stop {
        id: String,
    },
    Cancel {
        id: String,
    },
    /// The conversation is over: its cookies and what it read go.
    Forget {
        session: String,
    },
}

/// What Python said when it was asked back.
enum Back {
    Go(bool),
    Sounds(Vec<String>),
    Save(bool),
    Heard(Option<String>),
    Shown(bool),
    Own(bool),
}

impl Back {
    /// The type of the messages, there and back.
    fn kind(&self) -> &'static str {
        match self {
            Self::Go(_) => "redirect",
            Self::Sounds(_) => "sounds",
            Self::Save(_) => "save",
            Self::Heard(_) => "hear",
            Self::Shown(_) => "show",
            Self::Own(_) => "own",
        }
    }
}

/// Runs until Python closes the socket. `connect` makes the network, given Python's certificate
/// authorities.
pub fn serve(
    place: Place,
    connect: impl FnOnce(&Path) -> anyhow::Result<Arc<dyn Wire>>,
) -> anyhow::Result<()> {
    let mut socket = StdUnixStream::from(io::stdin().as_fd().try_clone_to_owned()?);
    socket
        .set_nonblocking(false)
        .and_then(|()| socket.peer_addr())
        .context("Jarvis starts this program, with a socket to it")?;
    // The calls have threads of their own.
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    let _taken = runtime.block_on(async { stay() })?;
    let hello = greeted(&mut socket)?;
    let wire = connect(&hello.certificates)?;
    greets(&mut socket)?;
    jarvis_program::ready(env!("CARGO_PKG_VERSION"), &hello.log_level);
    let toolbox = Toolbox::new(place, wire)?;
    let Some(about) = hello.agent else {
        socket.set_nonblocking(true)?;
        return runtime.block_on(run(socket, toolbox));
    };
    let toolbox = Arc::new(toolbox);
    let ended = voice::serve(socket, &about, &toolbox);
    runtime.block_on(toolbox.finish());
    ended
}

/// What Python says first.
#[derive(Deserialize)]
struct Hello {
    versions: Vec<u32>,
    certificates: PathBuf,
    /// The least severe lines to log, as Python logs.
    log_level: String,
    /// It has the voice, and wants its requests worked out.
    agent: Option<voice::About>,
}

/// Reads the first line and nothing past it, which is for whoever serves the rest.
fn greeted(socket: &mut StdUnixStream) -> anyhow::Result<Hello> {
    let mut line = Vec::new();
    let mut byte = [0];
    while line.len() < LONGEST_HELLO && socket.read(&mut byte)? == 1 && byte != *b"\n" {
        line.extend(byte);
    }
    let said: Value = serde_json::from_slice(&line).unwrap_or_default();
    anyhow::ensure!(said["type"] == "hello", "no hello");
    let hello: Hello = serde_json::from_value(said).map_err(|_| anyhow::anyhow!("no hello"))?;
    anyhow::ensure!(
        hello.versions.contains(&PROTOCOL),
        "Jarvis speaks another protocol, so build this program again"
    );
    Ok(hello)
}

/// Says that this program is ready.
fn greets(socket: &mut StdUnixStream) -> io::Result<()> {
    let hello = json!({
        "type": "hello",
        "version": PROTOCOL,
        "program": env!("CARGO_PKG_VERSION"),
    });
    socket.write_all(format!("{hello}\n").as_bytes())
}

/// Takes the signals that ask a process to end. A service manager sends them to Python too, whose
/// end is what ends this program.
fn stay() -> io::Result<[Signal; 3]> {
    Ok([
        signal(SignalKind::terminate())?,
        signal(SignalKind::interrupt())?,
        signal(SignalKind::hangup())?,
    ])
}

async fn run(socket: StdUnixStream, toolbox: Toolbox) -> anyhow::Result<()> {
    let python = Arc::new(OwnedFd::from(socket.try_clone()?));
    let (read, mut write) = UnixStream::from_std(socket)?.into_split();
    let mut read = BufReader::new(read);
    let (say, mut lines) = mpsc::unbounded_channel::<Line>();
    tokio::spawn(async move {
        while let Some(Line { said, written }) = lines.recv().await {
            let mut line = said.to_string();
            line.push('\n');
            if write.write_all(line.as_bytes()).await.is_err() {
                return; // Python is gone, and the end of the input says so
            }
            if let Some(written) = written {
                let _ = written.send(());
            }
        }
    });
    let program = Arc::new(Program {
        toolbox,
        link: Arc::new(Link {
            python,
            say,
            running: Mutex::default(),
            asked: Mutex::default(),
            looks: Mutex::default(),
            looked: AtomicU64::default(),
        }),
        answering: Mutex::default(),
    });
    let ended = loop {
        match next(&mut read).await {
            Ok(Some(Ok(said))) => program.take(said),
            Ok(Some(Err(Unread(line)))) => program.unread(&line),
            Ok(None) => break Ok(()),
            Err(error) => break Err(error),
        }
    };
    lock(&program.link.running).clear(); // nobody is left to answer
    // After that, as in `ask`. A switch waits in a thread, and the end would wait for it.
    lock(&program.link.asked).clear();
    lock(&program.link.looks).clear();
    program.toolbox.finish().await;
    let mut answering = std::mem::take(&mut *lock(&program.answering));
    while answering.join_next().await.is_some() {} // each has its line in the log
    ended
}

/// A line that is no message this program knows, or its beginning when it is too long.
struct Unread(Vec<u8>);

async fn next(read: &mut BufReader<OwnedReadHalf>) -> anyhow::Result<Option<Result<Said, Unread>>> {
    let mut line = Vec::new();
    let size = (&mut *read)
        .take(LONGEST_LINE)
        .read_until(b'\n', &mut line)
        .await?;
    if size == 0 {
        return Ok(None);
    }
    if !line.ends_with(b"\n") {
        skip_line(read).await?;
        return Ok(Some(Err(Unread(line))));
    }
    Ok(Some(
        serde_json::from_slice(&line).map_err(|_| Unread(line)),
    ))
}

/// Reads to the end of a line and keeps nothing of it.
async fn skip_line(read: &mut BufReader<OwnedReadHalf>) -> io::Result<()> {
    loop {
        let some = read.fill_buf().await?;
        let end = some.iter().position(|byte| *byte == b'\n');
        let (read_now, over) = (end.map_or(some.len(), |end| end + 1), some.is_empty());
        read.consume(read_now);
        if over || end.is_some() {
            return Ok(());
        }
    }
}

/// The `id` of a line that cannot be read as a whole: the first one of the line's own, never one from
/// inside its values.
fn id_of(line: &[u8]) -> Option<String> {
    let (mut depth, mut at) = (0_usize, 0);
    let (mut key, mut is_value) = (&b""[..], false);
    while let Some(byte) = line.get(at) {
        match byte {
            b'"' => {
                let from = at;
                at += 1;
                while *line.get(at)? != b'"' {
                    at += if line[at] == b'\\' { 2 } else { 1 };
                }
                let text = &line[from..=at];
                match (depth, is_value) {
                    (1, false) => key = text,
                    (1, true) if key == b"\"id\"" => return serde_json::from_slice(text).ok(),
                    _ => {}
                }
            }
            b'{' | b'[' => depth += 1,
            b'}' | b']' => depth = depth.checked_sub(1)?,
            b':' if depth == 1 => is_value = true,
            b',' if depth == 1 => is_value = false,
            _ => {}
        }
        at += 1;
    }
    None
}

/// One message to Python.
struct Line {
    said: Value,
    /// Told once it is in the socket, where Python finds it even if this program ends.
    written: Option<oneshot::Sender<()>>,
}

impl From<Value> for Line {
    fn from(said: Value) -> Self {
        Self {
            said,
            written: None,
        }
    }
}

struct Program {
    toolbox: Toolbox,
    link: Arc<Link>,
    /// Waits for the end of each call.
    answering: Mutex<JoinSet<()>>,
}

/// The way to Python, which each call has too.
struct Link {
    /// The socket, by which a call sees that Python has hung up.
    python: Arc<OwnedFd>,
    say: mpsc::UnboundedSender<Line>,
    running: Mutex<HashMap<String, (Canceller, Stop)>>,
    /// What the calls asked Python back, by call and type.
    asked: Mutex<HashMap<(String, &'static str), oneshot::Sender<Back>>>,
    /// The same of look-ups, by call and number, and how many there were.
    looks: Mutex<HashMap<(String, u64), oneshot::Sender<Value>>>,
    looked: AtomicU64,
}

impl Link {
    /// Tells a call that nothing it asked is answered.
    fn goes_unanswered(&self, id: &str) {
        lock(&self.asked).retain(|(call, _), _| *call != id);
        lock(&self.looks).retain(|(call, _), _| *call != id);
    }

    fn next_look(&self) -> u64 {
        self.looked.fetch_add(1, Ordering::Relaxed)
    }
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Program {
    fn take(self: &Arc<Self>, said: Said) {
        match said {
            Said::ToolCall {
                request,
                id,
                name,
                args,
                session,
                setting,
                stopped,
            } => {
                let stop = Stop::asked_by(self.link.python.clone());
                if stopped {
                    stop.set();
                }
                let call = Call {
                    request,
                    session,
                    name,
                    args,
                    setting,
                };
                self.start(id, call, stop);
            }
            Said::Redirect { id, go } => self.back(id, Back::Go(go)),
            Said::Sounds { id, sounds } => self.back(id, Back::Sounds(sounds)),
            Said::Save { id, go } => self.back(id, Back::Save(go)),
            Said::Hear { id, words } => self.back(id, Back::Heard(words)),
            Said::Show { id, ok } => self.back(id, Back::Shown(ok)),
            Said::Own { id, go } => self.back(id, Back::Own(go)),
            Said::LookUp { id, ask, said } => {
                if let Some(waiting) = lock(&self.link.looks).remove(&(id, ask)) {
                    let _ = waiting.send(said);
                }
            }
            Said::Stop { id } => {
                if let Some((_, stop)) = lock(&self.link.running).get(&id) {
                    stop.set();
                }
            }
            Said::Cancel { id } => {
                if let Some((call, _)) = lock(&self.link.running).remove(&id) {
                    call.cancel();
                }
                // After that: a question looks whether its call runs once it is in there.
                self.link.goes_unanswered(&id);
            }
            Said::Forget { session } => self.toolbox.forget(&session),
        }
    }

    /// Answers for a line that cannot be read. The line may hold what the owner asked, so it is not
    /// repeated.
    fn unread(&self, line: &[u8]) {
        let id = id_of(line);
        Event::new(
            Level::Warning,
            "tools.line.unread",
            "A line from Python cannot be read",
        )
        .error(if id.is_some() {
            "unreadable"
        } else {
            "no-call"
        })
        .write();
        let Some(id) = id else { return };
        if lock(&self.link.running).contains_key(&id) {
            // It answers what the call asked, which goes on without that answer.
            self.link.goes_unanswered(&id);
            return;
        }
        let said = json!({
            "type": "tool_result", "id": id, "result": null, "error": "unreadable",
        });
        let _ = self.link.say.send(said.into());
    }

    fn back(&self, id: String, said: Back) {
        if let Some(waiting) = lock(&self.link.asked).remove(&(id, said.kind())) {
            let _ = waiting.send(said);
        }
    }

    fn start(self: &Arc<Self>, id: String, call: Call, stop: Stop) {
        let (request, told) = (call.request.clone(), Told::new(&call.request, &call.name));
        let asks = Asks {
            link: self.link.clone(),
            request: request.clone(),
            id: id.clone(),
        };
        // Held until the call is in it: the call begins in another thread and may ask at once.
        let mut running = lock(&self.link.running);
        let call = self.toolbox.begin(call, &stop, Arc::new(asks));
        running.insert(id.clone(), (call.canceller(), stop));
        drop(running);
        let program = self.clone();
        let mut answering = lock(&self.answering);
        while answering.try_join_next().is_some() {} // those that are over
        answering.spawn(async move {
            // An empty result: the call failed inside after it may have asked the network, so Python
            // counts it as one this program had. One that was cancelled is not waited for.
            let result = call.await;
            told.ended(&result);
            let result = result.unwrap_or_else(|_| json!({}));
            if lock(&program.link.running).remove(&id).is_some() {
                let said = json!({
                    "type": "tool_result",
                    "request": request,
                    "id": id,
                    "result": result,
                });
                let _ = program.link.say.send(said.into());
            }
        });
    }
}

/// Asks Python back for one call.
struct Asks {
    link: Arc<Link>,
    request: String,
    id: String,
}

impl Asks {
    /// `None` when Python has no answer, also as it gave the call up or is gone. What cannot be ended,
    /// as it runs in a thread of its own, goes on then and would wait for ever.
    async fn ask(&self, kind: &'static str, mut asked: Value) -> Option<Back> {
        let (answer, waiting) = oneshot::channel();
        let question = (self.id.clone(), kind);
        lock(&self.link.asked).insert(question.clone(), answer);
        if !lock(&self.link.running).contains_key(&self.id) {
            lock(&self.link.asked).remove(&question);
            return None;
        }
        asked["type"] = kind.into();
        self.tell(asked)?;
        waiting.await.ok()
    }

    fn tell(&self, said: Value) -> Option<()> {
        self.link.say.send(self.marked(said).into()).ok()
    }

    fn marked(&self, mut said: Value) -> Value {
        said["request"] = self.request.as_str().into();
        said["id"] = self.id.as_str().into();
        said
    }
}

/// Forgets a question that nobody waits for any more.
struct Asked<'a>(&'a Asks, u64);

impl Drop for Asked<'_> {
    fn drop(&mut self) {
        lock(&self.0.link.looks).remove(&(self.0.id.clone(), self.1));
    }
}

impl lookups::Caller for Asks {
    fn look_up<'a>(&'a self, about: &'a str, mut asked: Value) -> Later<'a, Value> {
        Box::pin(async move {
            let (answer, waiting) = oneshot::channel();
            let number = self.link.next_look();
            lock(&self.link.looks).insert((self.id.clone(), number), answer);
            let _asked = Asked(self, number);
            if !lock(&self.link.running).contains_key(&self.id) {
                return Value::Null; // given up, as in `ask`
            }
            asked["about"] = about.into();
            asked["ask"] = number.into();
            lookups::Caller::tell(self, asked);
            waiting.await.unwrap_or_default()
        })
    }

    fn tell(&self, mut said: Value) {
        said["type"] = "look_up".into();
        self.tell(said);
    }
}

impl Gate for Asks {
    fn may_open<'a>(&'a self, address: &'a str) -> Later<'a, bool> {
        Box::pin(async move {
            let asked = json!({"url": address});
            matches!(self.ask("redirect", asked).await, Some(Back::Go(true)))
        })
    }
}

impl jarvis_tools_media::Caller for Asks {
    fn started(&self, text: &str, note: &str) {
        self.tell(json!({"type": "started", "text": text, "note": note}));
    }

    fn hear<'a>(&'a self, piece: Piece<'a>) -> Later<'a, Option<String>> {
        Box::pin(async move {
            match self.ask("hear", json!({"piece": piece})).await {
                Some(Back::Heard(words)) => words,
                _ => None,
            }
        })
    }

    fn show<'a>(&'a self, name: &'a str, file: &'a Path) -> Later<'a, bool> {
        Box::pin(async move {
            let asked = json!({"name": name, "file": file});
            matches!(self.ask("show", asked).await, Some(Back::Shown(true)))
        })
    }
}

impl jarvis_tools_spotify::Caller for Asks {
    fn sounds(&self, names: Vec<String>) -> Later<'_, Vec<Option<String>>> {
        Box::pin(async move {
            let mut all = Vec::with_capacity(names.len());
            for some in names.chunks(NAMES_AT_ONCE) {
                let some: Vec<String> = some
                    .iter()
                    .map(|name| name.chars().take(LONGEST_NAME).collect())
                    .collect();
                let mut said = match self.ask("sounds", json!({"names": some})).await {
                    Some(Back::Sounds(said)) => said.into_iter().map(Some).collect(),
                    _ => Vec::new(),
                };
                said.resize(some.len(), None);
                all.append(&mut said);
            }
            all
        })
    }

    fn keep(&self, memory: &Memory) -> Later<'_, ()> {
        let (written, wait) = oneshot::channel();
        let line = Line {
            said: self.marked(json!({"type": "keep", "kept": memory})),
            written: Some(written),
        };
        let _ = self.link.say.send(line);
        Box::pin(async move { drop(wait.await) }) // without Python there is no one to tell
    }

    fn may_save(&self) -> Later<'_, bool> {
        Box::pin(async { matches!(self.ask("save", json!({})).await, Some(Back::Save(true))) })
    }
}

impl switching::Caller for Asks {
    fn own<'a>(&'a self, what: &'a str) -> Later<'a, Option<bool>> {
        Box::pin(async move {
            match self.ask("own", json!({"what": what})).await {
                Some(Back::Own(yes)) => Some(yes),
                _ => None,
            }
        })
    }

    fn audit(&self, event: &str, about: Value) {
        self.tell(json!({"type": "own", "what": "audit", "event": event, "about": about}));
    }

    fn started(&self, line: &str) {
        self.tell(json!({"type": "started", "text": line, "note": ""}));
    }
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::{
        net::{IpAddr, SocketAddr},
        time::Duration,
    };

    use ended::End;
    use jarvis_program::log::Outcome;
    use jarvis_system::scope::{Job, Ran, Runner, Systemd, Trouble};
    use jarvis_tools_spotify::world::Computer;
    use jarvis_tools_web::wire::{Opened, Secure};

    use super::*;

    /// How many lists and objects a line may have in each other, itself among them. Python sends
    /// no more: `DEEPEST` in `jarvis_host/toolprogram.py`.
    const DEEPEST: usize = 127;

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

    /// A command that goes on until the test lets it go.
    #[derive(Default)]
    struct Goes {
        held: Mutex<Vec<Box<dyn std::any::Any + Send>>>,
        stops: Mutex<Vec<Stop>>,
    }

    impl Runner for Goes {
        fn run(
            &self,
            job: Job,
            stop: Stop,
        ) -> jarvis_system::scope::Later<'_, Result<Ran, Trouble>> {
            lock(&self.held).push(job.holds);
            lock(&self.stops).push(stop);
            Box::pin(std::future::pending())
        }
    }

    fn shell_call() -> Value {
        let args = json!({"command": "ls", "unit": "jarvis-shell-test", "until": 1e12});
        let setting = json!({
            "home": "/home/me", "workspace": null, "timeout_s": 20.0, "memory_max_mib": 64,
            "cpu_percent": 100, "tasks_max": 8, "room": 1000,
        });
        json!({
            "type": "tool_call", "request": "0f3c5a7e", "id": "1", "name": "pc_shell", "args": args,
            "session": "s", "setting": setting,
        })
    }

    /// Python has then said that the command may have run, and ended its scope.
    #[tokio::test]
    async fn a_call_is_stopped_once_python_has_hung_up_though_nobody_has_read_so() {
        let goes = Arc::new(Goes::default());
        let (say, _lines) = mpsc::unbounded_channel();
        let (python, ours) = StdUnixStream::pair().unwrap();
        let program = program(say, ours, goes.clone());
        program.take(serde_json::from_value(shell_call()).unwrap());
        while lock(&goes.stops).is_empty() {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        assert!(!lock(&goes.stops)[0].is_set());
        // For every copy: a child that another test starts holds one until it is its own program.
        python.shutdown(std::net::Shutdown::Both).unwrap();
        assert!(lock(&goes.stops)[0].is_set());
        lock(&goes.held).clear(); // nothing of it is left
    }

    /// A `stop` that follows its call can come too late.
    #[tokio::test]
    async fn a_call_for_a_request_that_has_ended_is_stopped_from_the_start() {
        let goes = Arc::new(Goes::default());
        let (say, _lines) = mpsc::unbounded_channel();
        let (_python, ours) = StdUnixStream::pair().unwrap();
        let program = program(say, ours, goes.clone());
        let mut call = shell_call();
        call["stopped"] = json!(true);
        program.take(serde_json::from_value(call).unwrap());
        while lock(&goes.stops).is_empty() {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        assert!(lock(&goes.stops)[0].is_set());
        lock(&goes.held).clear(); // nothing of it is left
    }

    /// Else a command of the user's could go on after the program that ends it.
    #[tokio::test]
    async fn the_program_ends_once_no_command_is_left() {
        let goes = Arc::new(Goes::default());
        let place = Place {
            networks: "/nonexistent".into(),
            world: Arc::new(Computer::default()),
            runner: goes.clone(),
            pc: Arc::new(jarvis_tools_processes::Computer),
            program: "/nonexistent".into(),
            log: None,
        };
        let (mut python, mut theirs) = StdUnixStream::pair().unwrap();
        let hello = json!({
            "type": "hello", "versions": [PROTOCOL], "certificates": "/nonexistent", "log_level": "ERROR",
        });
        let call = shell_call();
        std::io::Write::write_all(&mut python, format!("{hello}\n{call}\n").as_bytes()).unwrap();

        greeted(&mut theirs).unwrap();
        greets(&mut theirs).unwrap();
        theirs.set_nonblocking(true).unwrap();
        let toolbox = Toolbox::new(place, Arc::new(Fails)).unwrap();
        let mut serving = tokio::spawn(run(theirs, toolbox));
        while lock(&goes.held).is_empty() {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        assert!(!lock(&goes.stops)[0].is_set());
        python.shutdown(std::net::Shutdown::Both).unwrap(); // as Python hangs up

        let short = Duration::from_millis(100);
        assert!(tokio::time::timeout(short, &mut serving).await.is_err());
        assert!(lock(&goes.stops)[0].is_set());
        lock(&goes.held).clear();
        let ended = tokio::time::timeout(Duration::from_secs(5), serving).await;
        ended.unwrap().unwrap().unwrap();
    }

    /// Python counts a program that ends as crashed, and after a few crashes starts none any more.
    #[tokio::test]
    async fn a_line_that_cannot_be_read_ends_neither_the_program_nor_another_call() {
        let goes = Arc::new(Goes::default());
        let place = Place {
            networks: "/nonexistent".into(),
            world: Arc::new(Computer::default()),
            runner: goes.clone(),
            pc: Arc::new(jarvis_tools_processes::Computer),
            program: "/nonexistent".into(),
            log: None,
        };
        let (mut python, mut theirs) = StdUnixStream::pair().unwrap();
        let hello = json!({
            "type": "hello", "versions": [PROTOCOL], "certificates": "/nonexistent", "log_level": "ERROR",
        });
        std::io::Write::write_all(&mut python, format!("{hello}\n").as_bytes()).unwrap();
        greeted(&mut theirs).unwrap();
        greets(&mut theirs).unwrap();
        theirs.set_nonblocking(true).unwrap();
        python.set_nonblocking(true).unwrap();
        let toolbox = Toolbox::new(place, Arc::new(Fails)).unwrap();
        let serving = tokio::spawn(run(theirs, toolbox));
        let (read, mut write) = UnixStream::from_std(python).unwrap().into_split();
        let mut lines = BufReader::new(read).lines();
        let mut told = async || -> Value {
            let line = tokio::time::timeout(Duration::from_secs(5), lines.next_line()).await;
            serde_json::from_str(&line.unwrap().unwrap().unwrap()).unwrap()
        };
        let mut say = async |line: &[u8]| {
            write.write_all(line).await.unwrap();
            write.write_all(b"\n").await.unwrap();
        };
        assert_eq!(told().await["type"], "hello");
        say(shell_call().to_string().as_bytes()).await;
        while lock(&goes.stops).is_empty() {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }

        // As Python writes a call: its number before what it was given. One is with another order.
        let call = |id: usize, value: &str| {
            format!(
                "{{\"type\": \"tool_call\", \"request\": \"\", \"id\": \"{id}\", \"name\": \"no such call\", \
                 \"args\": {{\"id\": \"1\", \"a\": {value}}}, \"session\": \"s\", \"setting\": {{}}}}"
            )
        };
        let nested = |deep: usize| format!("{}{}", "[".repeat(deep), "]".repeat(deep));
        let mut bad: Vec<Vec<u8>> = [
            "NaN",
            "-Infinity",
            "1e400",
            &"9".repeat(400),
            &nested(DEEPEST - 1),
            &nested(100_000),
            "\"\\ud800\"",
            r#"["\", \"id\": \"9", NaN]"#,
        ]
        .iter()
        .enumerate()
        .map(|(at, value)| call(100 + at, value).into_bytes())
        .collect();
        let long = usize::try_from(LONGEST_LINE).unwrap();
        // The part that is not read any more may look like a whole call, and is none.
        let mut cut = call(100 + bad.len(), "\"");
        cut.truncate(cut.rfind("\"}, \"session\"").unwrap());
        cut.push_str(&"x".repeat(long - cut.len()));
        bad.push((cut + &call(300, "1") + &"x".repeat(long)).into());
        bad.push(
            b"{\"args\": {\"x\": \"y\", \"id\": \"1\", \"a\": [\"]\", NaN]}, \"id\": \"109\"}"
                .into(),
        );
        bad.push(b"{\"type\": \"no such type\", \"id\": \"110\", \"a\": \"\xff\"}".into());
        for (at, line) in bad.iter().enumerate() {
            say(line).await;
            let expected = json!({
                "type": "tool_result", "id": (100 + at).to_string(), "result": null, "error": "unreadable",
            });
            assert_eq!(told().await, expected);
        }
        for nobodys in [
            &b"what"[..],
            b"",
            b"[]",
            b"{\"id\": 1}",
            b"{\"args\": {\"x\": \"y\", \"id\": \"1\"}, NaN}",
            b"{\"a\": \"b",
            b"\xff",
        ] {
            say(nobodys).await; // there is nobody to answer
        }

        say(call(200, &nested(DEEPEST - 2)).as_bytes()).await;
        let last = told().await;
        assert_eq!(
            (&last["id"], &last["result"]),
            (&json!("200"), &Value::Null)
        );
        assert!(last.get("error").is_none());
        assert!(!lock(&goes.stops)[0].is_set());
        assert!(!serving.is_finished());
        lock(&goes.held).clear(); // nothing of it is left
        serving.abort();
    }

    /// Python answers what a call asked. Without that answer the call would wait until Python takes
    /// the program for one that hangs, and ends it.
    #[tokio::test]
    async fn a_call_whose_answer_cannot_be_read_goes_on_without_it() {
        let (say, mut lines) = mpsc::unbounded_channel();
        let (_python, ours) = StdUnixStream::pair().unwrap();
        let goes = Arc::new(Goes::default());
        let program = program(say, ours, goes.clone());
        for id in ["1", "2"] {
            let mut call = shell_call();
            call["id"] = id.into();
            program.take(serde_json::from_value(call).unwrap());
        }
        let asked = |id: &'static str| {
            let program = program.clone();
            tokio::spawn(async move {
                let asks = Asks {
                    link: program.link.clone(),
                    request: String::new(),
                    id: id.into(),
                };
                asks.ask("hear", json!({})).await.is_some()
            })
        };
        let (one, other) = (asked("1"), asked("2"));
        for _ in 0..2 {
            assert_eq!(lines.recv().await.unwrap().said["type"], "hear");
        }
        program.unread(br#"{"type": "hear", "id": "1", "words": NaN}"#);
        let one = tokio::time::timeout(Duration::from_secs(5), one).await;
        assert!(!one.unwrap().unwrap());
        assert!(!other.is_finished());
        assert!(lock(&program.link.running).contains_key("1"));
        assert!(lines.try_recv().is_err());
        while lock(&goes.held).len() < 2 {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        lock(&goes.held).clear(); // nothing of it is left
    }

    #[tokio::test]
    async fn a_call_that_is_given_up_waits_for_no_answer() {
        let (say, mut lines) = mpsc::unbounded_channel();
        let (_python, ours) = StdUnixStream::pair().unwrap();
        let goes = Arc::new(Goes::default());
        let program = program(say, ours, goes.clone());
        program.take(serde_json::from_value(shell_call()).unwrap());
        while lock(&goes.held).is_empty() {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        let ask = || async {
            let asks = Asks {
                link: program.link.clone(),
                request: String::new(),
                id: "1".into(),
            };
            let asked = asks.ask("own", json!({}));
            tokio::time::timeout(Duration::from_secs(5), asked).await
        };
        let gives_up = async {
            assert_eq!(lines.recv().await.unwrap().said["type"], "own");
            program.take(Said::Cancel { id: "1".into() });
        };
        // Given up while it waits, and before it asks.
        let (asked, ()) = tokio::join!(ask(), gives_up);
        assert!(asked.unwrap().is_none());
        assert!(ask().await.unwrap().is_none());
        assert!(lock(&program.link.asked).is_empty());
        let (link, request, id) = (program.link.clone(), String::new(), "1".into());
        let asks = Asks { link, request, id };
        let looks = lookups::Caller::look_up(&asks, "page", json!({}));
        let looked = tokio::time::timeout(Duration::from_secs(5), looks).await;
        assert_eq!(looked.unwrap(), Value::Null);
        lock(&goes.held).clear(); // nothing of it is left
    }

    #[tokio::test]
    async fn each_question_of_a_look_up_is_answered_by_its_number_or_forgotten() {
        let (say, mut lines) = mpsc::unbounded_channel();
        let (_python, ours) = StdUnixStream::pair().unwrap();
        let goes = Arc::new(Goes::default());
        let program = program(say, ours, goes.clone());
        program.take(serde_json::from_value(shell_call()).unwrap());
        let mut asked = Vec::new();
        for number in 0..3 {
            let link = program.link.clone();
            let work = tokio::spawn(async move {
                let (request, id) = (String::new(), "1".into());
                let asks = Asks { link, request, id };
                lookups::Caller::look_up(&asks, "page", json!({})).await
            });
            let said = lines.recv().await.unwrap().said;
            assert_eq!(
                [&said["type"], &said["about"], &said["ask"]],
                [&json!("look_up"), &json!("page"), &json!(number)]
            );
            asked.push(work);
        }
        let [first, second, third] = <[_; 3]>::try_from(asked).unwrap();
        let short = Duration::from_secs(5);

        let answer = json!({"type": "look_up", "id": "1", "ask": 1, "said": "tea"});
        program.take(serde_json::from_value(answer).unwrap());
        let second = tokio::time::timeout(short, second).await;
        assert_eq!(second.unwrap().unwrap(), "tea");

        third.abort();
        assert!(third.await.unwrap_err().is_cancelled());
        assert_eq!(lock(&program.link.looks).len(), 1);

        program.unread(br#"{"type": "look_up", "id": "1", "ask": 0, "said": NaN}"#);
        let first = tokio::time::timeout(short, first).await;
        assert_eq!(first.unwrap().unwrap(), Value::Null);
        while lock(&goes.held).is_empty() {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        lock(&goes.held).clear(); // nothing of it is left
    }

    async fn result_of(name: &str, args: Value) -> Value {
        answer_of(name, args, Value::Null).await
    }

    fn program(
        say: mpsc::UnboundedSender<Line>,
        python: StdUnixStream,
        runner: Arc<dyn Runner>,
    ) -> Arc<Program> {
        let place = Place {
            networks: "/nonexistent".into(),
            world: Arc::new(Computer::default()),
            runner,
            pc: Arc::new(jarvis_tools_processes::Computer),
            program: "/nonexistent".into(),
            log: None,
        };
        Arc::new(Program {
            toolbox: Toolbox::new(place, Arc::new(Fails)).unwrap(),
            link: Arc::new(Link {
                python: Arc::new(python.into()),
                say,
                running: Mutex::default(),
                asked: Mutex::default(),
                looks: Mutex::default(),
                looked: AtomicU64::default(),
            }),
            answering: Mutex::default(),
        })
    }

    #[tokio::test]
    async fn a_look_up_whose_request_has_ended_asks_nothing() {
        let (say, mut lines) = mpsc::unbounded_channel();
        let (_python, ours) = StdUnixStream::pair().unwrap();
        let program = program(say, ours, Arc::new(Systemd));
        let links = json!({
            "conversation": "0", "seen": 0, "given": [], "web": false, "challenges": [],
        });
        let web = json!({
            "now": 0, "ahead": 0, "twelve_hour": false, "uptime": 0.0,
            "service": "http://127.0.0.1:1", "results": 1, "page_chars": 900, "read_ahead": 0,
            "read_first": 0, "comments": 1, "checks_sources": true, "knows_given": true,
            "offers_browser": false, "browses": false, "asks": false, "outside": false, "words": "",
            "hears": false, "mine": [],
        });
        let call = json!({
            "type": "tool_call", "request": "0f3c5a7e", "id": "1", "name": "web_search",
            "args": {"query": "kettle"}, "session": "s", "setting": {"links": links, "web": web},
        });
        for (stopped, first) in [(false, "look_up"), (true, "tool_result")] {
            let mut call = call.clone();
            call["stopped"] = stopped.into();
            call["id"] = first.into();
            program.take(serde_json::from_value(call).unwrap());
            assert_eq!(lines.recv().await.unwrap().said["type"], first);
        }
    }

    async fn answer_of(name: &str, args: Value, setting: Value) -> Value {
        let (say, mut lines) = mpsc::unbounded_channel();
        let (_python, ours) = StdUnixStream::pair().unwrap();
        let program = program(say, ours, Arc::new(Systemd));
        program.take(Said::ToolCall {
            request: "0f3c5a7e".into(),
            id: "1".into(),
            name: name.into(),
            args,
            session: "s".into(),
            setting,
            stopped: false,
        });
        lines.recv().await.unwrap().said["result"].take()
    }

    /// Python holds a site to its pauses after the first, and not after the second.
    #[tokio::test]
    async fn a_call_that_failed_inside_is_told_from_one_that_was_not_taken() {
        let args = json!({"url": "http://public.example/", "limit": 10});
        assert_eq!(result_of("fetch", args).await, json!({}));
        assert_eq!(result_of("no such call", json!({})).await, Value::Null);
    }

    /// Whoever asks sends nothing without `"allowed": true`.
    #[tokio::test]
    async fn the_gate_is_asked_and_refuses_what_it_cannot_read() {
        let call = json!({
            "tool": {
                "name": "read_file", "known": true, "side_effect": false, "contained": false,
                "sends_out": false, "targets": [], "unsteered": false, "serious": "", "hashed": [],
                "withheld": [], "typed_words": false, "owner_only": null,
            },
            "args": {"path": "notes.md"}, "bound": null, "asked": "", "place": null,
            "request": {
                "foreign": false, "delegated": false, "scheduled": false, "overlap": false,
                "noted": "", "private": false, "words": ["Read it"], "outside": [],
                "first_outside": null, "heard": [], "lost": [], "keeps": 1000, "printed": [],
                "before": {}, "inspected": [],
            },
            "settings": {
                "class": "safe", "profile": "live", "web_root": "",
                "actions": {"limit": 30, "window_s": 60.0, "full": false},
            },
        });
        let mut denied = call.clone();
        denied["settings"]["class"] = "deny".into();
        let mut unread = call.clone();
        unread["request"].as_object_mut().unwrap().remove("foreign");
        // Python fills in the arguments and their digest.
        let line = json!({"event": "tool_call", "verdict": "run", "reason": "class safe"});
        assert_eq!(
            result_of("gate", call).await,
            json!({"runs": true, "refusal": null, "lines": [line]})
        );
        for (asked, part) in [
            (denied, "switched off"),
            (unread, "could not be decided"),
            (json!({}), "could not be decided"),
        ] {
            let said = result_of("gate", asked).await;
            assert_eq!(said["runs"], false);
            let text = said["refusal"]["text"].as_str().unwrap();
            assert!(text.contains(part), "{said}");
        }
    }

    #[tokio::test]
    async fn a_request_to_the_web_is_judged_in_two_calls() {
        let asked = |sends: &str| json!({"requests": [{"about_to": "search the web", "sends": sends}], "user": "", "off": []});
        let long = result_of("filter_question", asked(&"ä".repeat(30_000))).await;
        assert_eq!(long, json!({"too_long": true}));
        let asked = asked("herons");
        let question = result_of("filter_question", asked.clone()).await;
        let name = &question["tool"]["function"]["name"];
        assert_eq!(question["messages"][1]["role"], "user");
        let mut again = asked.clone();
        again["again"] = json!("violence");
        let again = result_of("filter_question", again).await;
        assert!(again["max_tokens"].as_u64() > question["max_tokens"].as_u64());
        assert_eq!(again["messages"][1], question["messages"][1]);
        let verdict = async |arguments: &str| {
            let call = json!({"function": {"name": name, "arguments": arguments}});
            let args = json!({"message": {"tool_calls": [call]}, "off": []});
            result_of("filter_verdict", args).await
        };
        let allow = "{\"verdict\": \"allow\"}";
        assert_eq!(verdict(allow).await, json!({"allowed": true}));
        assert_eq!(verdict("allow").await, json!({"allowed": null}));
        let refused = verdict("{\"verdict\": \"violence\"}").await;
        assert_eq!(refused["allowed"], false);
        assert_eq!(refused["filter"], "violence");
        assert!(refused["says"].is_string());
        for name in ["filter_question", "filter_verdict"] {
            assert_eq!(result_of(name, json!({"off": []})).await, Value::Null);
        }
    }

    /// Every shape that the web, Spotify and videos answer in.
    #[test]
    fn how_a_call_ended_is_read_from_its_answer() {
        let ends = |result: Value| {
            let end = End::of(&Ok(result));
            (end.outcome, end.error)
        };
        let failed = |kind: &str| {
            let failed = json!({
                "kind": kind, "text": "A name", "outside": true, "status": 502, "reason": "", "note": "",
            });
            json!({"failed": failed, "kept": {"blocked": null, "queued": []}})
        };
        let answer = |ok: bool| json!({"answer": {"ok": ok, "text": "A name", "acted": !ok}});
        for (result, outcome, error) in [
            (Value::Null, Outcome::Refused, "left-to-python"),
            // The web's.
            (json!({"ok": true, "text": "It's noon."}), Outcome::Ok, ""),
            (
                json!({"ok": true, "found": [{"id": "a"}], "pause": 1.0}),
                Outcome::Ok,
                "",
            ),
            (
                json!({"ok": false, "text": "No such place."}),
                Outcome::Failed,
                "",
            ),
            (
                json!({"ok": false, "status": 404, "url": "a"}),
                Outcome::Failed,
                "",
            ),
            (
                json!({"ok": false, "busy": 3.0, "why": ""}),
                Outcome::Failed,
                "busy",
            ),
            (
                json!({"ok": false, "busy": null, "why": "down"}),
                Outcome::Failed,
                "",
            ),
            // Spotify's.
            (
                json!({"args": {"query": "A name"}, "kept": {}}),
                Outcome::Ok,
                "",
            ),
            (json!({"args": {}}), Outcome::Ok, ""),
            (answer(true), Outcome::Ok, ""),
            (answer(false), Outcome::Failed, ""),
            (json!({"artists": ["A name"], "kept": {}}), Outcome::Ok, ""),
            (json!({"artists": []}), Outcome::Ok, ""),
            (json!({"artists": null}), Outcome::Failed, "no-library"),
            // A video's.
            (json!({"line": "The video is downloaded."}), Outcome::Ok, ""),
            (
                json!({"seen": {"text": "A name", "note": ""}}),
                Outcome::Ok,
                "",
            ),
            (failed("stopped"), Outcome::Stopped, ""),
            // A command's.
            (
                json!({"done": {"text": "Exit status 0.", "ok": true}}),
                Outcome::Ok,
                "",
            ),
            (
                json!({"done": {"text": "Stopped: A name", "ok": false}}),
                Outcome::Failed,
                "",
            ),
            (
                json!({"stopped": true, "ended": true}),
                Outcome::Stopped,
                "",
            ),
            (json!({}), Outcome::Failed, "inside"),
            (failed("operation"), Outcome::Failed, "operation"),
            (failed("no_device"), Outcome::Failed, "no_device"),
            (failed("uncertain"), Outcome::Failed, "uncertain"),
        ] {
            assert_eq!(
                ends(result.clone()),
                (outcome, error.to_owned()),
                "{result}"
            );
        }
    }

    #[test]
    fn a_status_and_a_count_are_read_wherever_an_answer_holds_them() {
        let counts = |result: Value| {
            let end = End::of(&Ok(result));
            (end.status, end.found)
        };
        assert_eq!(
            counts(json!({"ok": false, "status": 404})),
            (Some(404), None)
        );
        assert_eq!(
            counts(json!({"failed": {"status": 502}})),
            (Some(502), None)
        );
        assert_eq!(counts(json!({"failed": {"status": null}})), (None, None));
        for found in [
            json!([1, 2]),
            json!({"hits": [1, 2], "answers": []}),
            json!({"pictures": [1, 2]}),
        ] {
            assert_eq!(counts(json!({"ok": true, "found": found})), (None, Some(2)));
        }
    }

    const SAYS: &str = "JARVIS_TEST_SAYS";

    /// A child process does the calls, since what is logged goes to the whole process's output.
    #[tokio::test]
    async fn each_call_has_a_line_that_says_how_it_ended_and_not_what_it_asked() {
        if std::env::var_os(SAYS).is_some() {
            let args = json!({"url": "http://secret-plan.example/", "limit": 10});
            result_of("fetch", args).await;
            result_of("no such call", json!({"query": "secret-plan"})).await;
            let setting = json!({
                "client_id": "secret-plan", "file": "/nonexistent/secret-plan", "device_name": "",
                "close_match": 0.9, "loose_match": 0.6, "queue_max": 1, "search_pages": 1,
                "library_refresh_s": 1.0,
            });
            let step = json!({"step": "run", "args": {}});
            answer_of("spotify_refresh", step, setting).await;
            let file = std::env::temp_dir().join(format!("my-plan-{}", std::process::id()));
            let socket = std::os::unix::net::UnixListener::bind(&file); // cannot be opened to read
            let boundary = json!({
                "home": "/nonexistent",
                "read_roots": ["/"],
                "write_roots": [],
                "deny": [],
                "deny_paths": [],
                "protected": [],
                "hidden_allow": [],
                "workspace": null,
                "workspace_given": null,
                "opens_every_name": false,
            });
            let setting = json!({"boundary": boundary, "room": 4000});
            answer_of("read_file", json!({"path": file}), setting).await;
            drop(socket);
            let _ = std::fs::remove_file(file);
            return;
        }
        let name = "tests::each_call_has_a_line_that_says_how_it_ended_and_not_what_it_asked";
        let child = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", name, "--nocapture"])
            .env(SAYS, "1")
            .output()
            .unwrap();
        let said = String::from_utf8(child.stderr).unwrap();
        for private in ["secret-plan", "my-plan"] {
            assert!(!said.contains(private), "{said}");
        }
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
                ["0f3c5a7e", "spotify_refresh", "failed", "auth"],
                ["0f3c5a7e", "read_file", "failed", "failed"],
            ]
        );
        let file: Vec<_> = lines
            .iter()
            .filter(|line| line["event"] == "files.failed")
            .map(|line| (&line["request"], &line["what"], &line["error"]))
            .collect();
        assert_eq!(
            file,
            [(&json!("0f3c5a7e"), &json!("read"), &json!("unopened"))]
        );
    }
}
