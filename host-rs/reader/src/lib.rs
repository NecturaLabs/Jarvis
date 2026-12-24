//! `jarvis-reader`, the small Python process that makes text of a page and drives a browser (ADR 0087).
//!
//! It starts with the first question, as a child of this program, with one end of an unnamed pair of
//! sockets. Each question goes to it with a socket of its own, on which both then talk ([`Talk`]).
//! It ends when its end of the pair closes: after a minute that nobody used it, or with this program.
//! One that ends by itself is started anew with the next question, unless that came too often, and one
//! that says nothing any more is left to end.

use std::{
    collections::HashMap,
    io::{self, Write as _},
    os::unix::net::UnixStream as StdUnixStream,
    process::Stdio,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    time::Duration,
};

use anyhow::Context as _;
use jarvis_logs::of_child;
use jarvis_program::log::{Event, Level, Place, place_of_all};
use rustix::net::{AddressFamily, SocketFlags, SocketType, socketpair};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncReadExt as _, BufReader},
    net::UnixStream,
    process::{Child, ChildStderr, Command},
    sync::Notify,
    time::{Instant, sleep_until, timeout},
};

mod talk;

pub use jarvis_speech::Talk;
pub use talk::send;

/// How long it stays without a question.
const IDLE: Duration = Duration::from_secs(60);
/// How long it may take to end once its socket closed: a browser may still have to close.
const LAST: Duration = Duration::from_secs(30);
/// So many times within `CRASH_WINDOW` it may end by itself. Then nobody gets it for as long.
const CRASHES: usize = 5;
const CRASH_WINDOW: Duration = Duration::from_secs(60);
/// The most that is read of one line of its log.
const LONGEST_LINE: u64 = 64 * 1024;

/// How it is started. The Python server says so while there is one.
#[derive(Clone, Deserialize)]
pub struct Told {
    command: Vec<String>,
    /// All of it: it gets nothing of this program's own.
    environment: HashMap<String, String>,
    /// The first thing it hears: what the owner set.
    first: Value,
}

impl Told {
    pub fn new(command: Vec<String>, environment: HashMap<String, String>, first: Value) -> Self {
        Self {
            command,
            environment,
            first,
        }
    }

    /// The same, started by another command and with one more variable.
    #[must_use]
    pub fn started_as(&self, command: Vec<String>, more: (String, String)) -> Self {
        let mut told = Self {
            command,
            ..self.clone()
        };
        told.environment.extend([more]);
        told
    }
}

/// What it is asked. All but a look-up are answered by [`Talk::whole`], and `left` is how many seconds
/// the request still has.
#[derive(Serialize)]
#[serde(tag = "what", rename_all = "snake_case")]
pub enum Question<'a> {
    /// A look-up for a computer. What it sends was judged here, and so is each site that it leads to
    /// when it is `judged`.
    LookUp {
        request: &'a str,
        profile: &'a str,
        name: &'a str,
        args: &'a Map<String, Value>,
        judged: bool,
    },
    /// The words and pictures of a page, whose bytes come over the talk.
    Page {
        request: &'a str,
        url: &'a str,
        kind: &'a str,
        content_type: &'a str,
    },
    /// The same of a page, or the bytes of a `picture`, at an address that this program cannot fetch:
    /// its site speaks no TLS that both know. Each redirect is asked about.
    Fetch {
        request: &'a str,
        url: &'a str,
        picture: bool,
    },
    /// A page as a browser reads it, which is gone after it.
    Browse {
        request: &'a str,
        url: &'a str,
        left: f64,
    },
    /// A browser that stays open until the talk ends, and is told what to do over it. With `preview` it
    /// shows a folder of the user's and reaches nothing else.
    Browser {
        request: &'a str,
        /// Seconds without use after which it closes.
        idle: f64,
        preview: Option<&'a Value>,
    },
}

pub struct Reader {
    told: Told,
    /// Who takes the lines of its log. Without anybody the Python server reads them on the standard
    /// error it gave this program.
    log: Option<Place>,
    state: Arc<Mutex<State>>,
}

#[derive(Default)]
struct State {
    running: Option<Arc<Running>>,
    /// When it last ended by itself.
    crashes: Vec<Instant>,
}

impl State {
    fn forget(&mut self, running: &Arc<Running>) {
        self.running.take_if(|it| Arc::ptr_eq(it, running));
    }
}

struct Running {
    /// Any connected Unix socket fits the type: this one keeps packets apart.
    socket: UnixStream,
    used: Mutex<Used>,
    /// That somebody let go of it.
    left: Notify,
}

struct Used {
    by: usize,
    last: Instant,
}

/// While this is there, the process is in use.
pub struct Lease(Arc<Running>);

impl Lease {
    fn new(running: &Arc<Running>) -> Self {
        lock(&running.used).by += 1;
        Self(Arc::clone(running))
    }

    /// Whether both hold the same process.
    pub fn is_same(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.0, &other.0)
    }
}

impl Drop for Lease {
    fn drop(&mut self) {
        let mut used = lock(&self.0.used);
        used.by -= 1;
        used.last = Instant::now();
        self.0.left.notify_one();
    }
}

impl Reader {
    pub fn new(told: Told) -> Self {
        Self {
            told,
            log: place_of_all(),
            state: Arc::default(),
        }
    }

    /// One whose lines `log` takes, for a program that has no Python server to read them.
    pub fn logging(told: Told, log: Option<Place>) -> Self {
        Self {
            log: log
                .or_else(place_of_all)
                .or_else(|| Some(Arc::new(|_: &str| {}))),
            ..Self::new(told)
        }
    }

    /// Has it start when it does not run, as a question is about to come. Whoever asks hears why it did
    /// not.
    pub fn warm(&self) {
        let _ = self.running();
    }

    /// Asks it something, and starts it when it does not run. The talk ends when it does.
    pub async fn ask(&self, question: &Question<'_>) -> anyhow::Result<(Talk, Lease)> {
        let words = serde_json::to_vec(question)?;
        let (ours, theirs) = StdUnixStream::pair()?;
        let mut lease = self.running()?;
        if send(&lease.0.socket, &words, Some(&theirs)).await.is_err() {
            // It has ended, and its watcher has not said so yet. It heard nothing of this.
            lock(&self.state).forget(&lease.0);
            lease = self.running()?;
            send(&lease.0.socket, &words, Some(&theirs)).await?;
        }
        Ok((Talk::new(ours)?, lease))
    }

    /// Has the next question start another one: this one says nothing any more. Whoever still waits
    /// for it may go on, and it ends once nobody does.
    pub fn leave(&self, used: &Lease) {
        lock(&self.state).forget(&used.0);
        let words = "The reader of pages says nothing any more. The next look-up starts another";
        Event::new(Level::Error, "program.refused", words)
            .code("program", "jarvis-reader")
            .write();
    }

    fn running(&self) -> anyhow::Result<Lease> {
        let mut state = lock(&self.state);
        if let Some(running) = &state.running {
            return Ok(Lease::new(running));
        }
        let now = Instant::now();
        state.crashes.retain(|at| now - *at < CRASH_WINDOW);
        anyhow::ensure!(state.crashes.len() < CRASHES, "it ended too often");
        let started = self.start();
        if started.is_err() {
            state.crashes.push(now);
        }
        let (child, running) = started.context("it did not start")?;
        let lease = Lease::new(&running);
        state.running = Some(Arc::clone(&running));
        drop(state);
        tokio::spawn(watch(Arc::clone(&self.state), child, running));
        Ok(lease)
    }

    fn start(&self) -> io::Result<(Child, Arc<Running>)> {
        let kind = SocketType::SEQPACKET;
        let (ours, theirs) = socketpair(AddressFamily::UNIX, kind, SocketFlags::CLOEXEC, None)?;
        let ours = StdUnixStream::from(ours);
        ours.set_nonblocking(true)?;
        let (program, args) = self
            .told
            .command
            .split_first()
            .ok_or(io::ErrorKind::NotFound)?;
        // It is the first packet, so there is room for it.
        (&ours).write_all(&serde_json::to_vec(&self.told.first)?)?;
        let said = match self.log {
            Some(_) => Stdio::piped(),
            None => Stdio::inherit(),
        };
        let mut started = Command::new(program)
            .args(args)
            .env_clear()
            .envs(&self.told.environment)
            .current_dir("/")
            .stdin(theirs)
            .stdout(Stdio::null())
            .stderr(said)
            .spawn()?;
        if let (Some(log), Some(said)) = (&self.log, started.stderr.take()) {
            tokio::spawn(pass_on(said, Arc::clone(log)));
        }
        let running = Running {
            socket: UnixStream::from_std(ours)?,
            used: Mutex::new(Used {
                by: 0,
                last: Instant::now(),
            }),
            left: Notify::new(),
        };
        Ok((started, Arc::new(running)))
    }
}

/// Gives each line of its log to `log`, until it has ended.
async fn pass_on(said: ChildStderr, log: Place) {
    let mut said = BufReader::new(said);
    let mut line = Vec::new();
    while matches!(
        (&mut said)
            .take(LONGEST_LINE)
            .read_until(b'\n', &mut line)
            .await,
        Ok(1..)
    ) {
        let text = String::from_utf8_lossy(&line);
        if !text.trim().is_empty() {
            log(&of_child(text.trim_end()));
        }
        line.clear();
    }
}

/// Ends the process once nobody used it for a while, and notes when it ends by itself. A program that ends
/// closes its socket, too: the process then closes what it opened by itself.
async fn watch(state: Arc<Mutex<State>>, mut child: Child, running: Arc<Running>) {
    loop {
        let until = {
            let used = lock(&running.used);
            (used.by == 0).then(|| used.last + IDLE)
        };
        let idle = async {
            match until {
                Some(until) => sleep_until(until).await,
                None => std::future::pending().await,
            }
        };
        tokio::select! {
            ended = child.wait() => {
                let mut state = lock(&state);
                state.forget(&running);
                state.crashes.push(Instant::now());
                drop(state);
                let ended = ended.ok().and_then(|ended| ended.code());
                Event::new(Level::Error, "program.ended", "The reader of pages ended by itself")
                    .code("program", "jarvis-reader")
                    .whole("exit", ended.unwrap_or(-1).into())
                    .write();
                return;
            }
            () = running.left.notified() => {}
            () = idle => {
                let mut state = lock(&state);
                // Whoever asked just now holds it already.
                if lock(&running.used).by == 0 {
                    state.forget(&running);
                    break;
                }
            }
        }
    }
    let _ = rustix::net::shutdown(&running.socket, rustix::net::Shutdown::Both);
    if timeout(LAST, child.wait()).await.is_err() {
        let _ = child.kill().await;
    }
}

fn lock<T>(kept: &Mutex<T>) -> MutexGuard<'_, T> {
    kept.lock().unwrap_or_else(PoisonError::into_inner)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn reader(script: &str) -> Reader {
        Reader::new(Told {
            command: ["/bin/sh", "-c", script].map(str::to_owned).to_vec(),
            environment: HashMap::new(),
            first: serde_json::json!({}),
        })
    }

    fn question(args: &Map<String, Value>) -> Question<'_> {
        Question::LookUp {
            request: "1",
            profile: "2",
            name: "web_read",
            args,
            judged: true,
        }
    }

    fn runs(reader: &Reader) -> bool {
        lock(&reader.state).running.is_some()
    }

    #[tokio::test]
    async fn one_process_answers_all_and_a_dead_one_is_replaced() {
        let reader = reader("cat > /dev/null");
        let args = Map::new();
        let (_talk, one) = reader.ask(&question(&args)).await.unwrap();
        let (_other, two) = reader.ask(&question(&args)).await.unwrap();
        assert!(Arc::ptr_eq(&one.0, &two.0));
        let _ = rustix::net::shutdown(&one.0.socket, rustix::net::Shutdown::Both);
        while runs(&reader) {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        let (_talk, three) = reader.ask(&question(&args)).await.unwrap();
        assert!(!Arc::ptr_eq(&one.0, &three.0));
        assert_eq!(lock(&reader.state).crashes.len(), 1);
    }

    #[tokio::test]
    async fn one_that_was_started_early_is_the_one_that_is_asked() {
        let reader = reader("cat > /dev/null");
        reader.warm();
        let early = lock(&reader.state).running.clone().unwrap();
        let (_talk, asked) = reader.ask(&question(&Map::new())).await.unwrap();
        assert!(Arc::ptr_eq(&early, &asked.0));
    }

    #[tokio::test]
    async fn its_log_lines_are_this_programs_when_nobody_else_reads_them() {
        let line = r#"{"msg": "It broke off", "process": "jarvis-reader", "pid": 7}"#;
        let mut reader = reader(&format!("echo '{line}' >&2; echo; echo 'no line' >&2; cat"));
        let (says, mut said) = tokio::sync::mpsc::unbounded_channel();
        reader.log = Some(Arc::new(move |line| {
            says.send(line.to_owned()).unwrap();
        }));
        let args = Map::new();
        let (_talk, _lease) = reader.ask(&question(&args)).await.unwrap();
        for (process, msg) in [("jarvis-reader", "It broke off"), ("", "no line")] {
            let line: Value = serde_json::from_str(&said.recv().await.unwrap()).unwrap();
            assert_eq!(
                (&line["process"], &line["msg"]),
                (&process.into(), &msg.into())
            );
        }
    }

    #[tokio::test]
    async fn one_that_ends_too_often_is_not_started_for_a_minute() {
        // It ends once it has heard its first packet and the question.
        let ends = "dd bs=64k count=2 of=/dev/null 2>/dev/null; exit 3";
        for script in [ends, ""] {
            let mut reader = reader(script);
            if script.is_empty() {
                reader.told.command = vec!["/nonexistent".into()];
            }
            let args = Map::new();
            for _ in 0..CRASHES {
                if let Ok((mut talk, _lease)) = reader.ask(&question(&args)).await {
                    assert!(talk.answer().await.is_err());
                }
                while runs(&reader) {
                    tokio::time::sleep(Duration::from_millis(5)).await;
                }
            }
            let refused = reader.ask(&question(&args)).await.err().unwrap();
            assert_eq!(refused.to_string(), "it ended too often");
            let earlier = Instant::now().checked_sub(CRASH_WINDOW).unwrap();
            lock(&reader.state).crashes.fill(earlier);
            let again = reader.ask(&question(&args)).await;
            assert_eq!(again.is_ok(), !script.is_empty());
        }
    }

    #[tokio::test]
    async fn it_ends_after_a_minute_without_use_and_not_while_it_is_used() {
        let reader = reader("cat > /dev/null");
        let args = Map::new();
        let (_talk, lease) = reader.ask(&question(&args)).await.unwrap();
        let process = Arc::clone(&lease.0);
        // Time is only stopped once the process runs: a clock that jumps must not outrun it.
        tokio::time::pause();
        tokio::time::advance(IDLE * 3).await;
        for _ in 0..10 {
            tokio::task::yield_now().await; // its watcher has its turn
        }
        assert!(runs(&reader));
        drop(lease);
        tokio::time::advance(IDLE - Duration::from_secs(1)).await;
        tokio::task::yield_now().await;
        assert!(runs(&reader));
        assert_eq!(Arc::strong_count(&process), 3); // here, in the state and with its watcher
        tokio::time::advance(Duration::from_secs(2)).await;
        tokio::time::resume();
        while runs(&reader) || Arc::strong_count(&process) > 1 {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        assert!(lock(&reader.state).crashes.is_empty());
    }

    #[tokio::test]
    async fn one_that_does_not_end_is_killed() {
        let reader = reader("echo $$ >&0; exec sleep 600");
        let args = Map::new();
        let (_talk, lease) = reader.ask(&question(&args)).await.unwrap();
        lease.0.socket.readable().await.unwrap();
        let mut pid = [0; 16];
        let read = lease.0.socket.try_read(&mut pid).unwrap();
        let pid = String::from_utf8_lossy(&pid[..read]).trim().to_owned();
        let runs = || std::path::Path::new("/proc").join(&pid).exists();
        tokio::time::pause();
        drop(lease);
        tokio::task::yield_now().await;
        tokio::time::advance(IDLE + Duration::from_secs(1)).await;
        tokio::task::yield_now().await;
        assert!(runs());
        tokio::time::advance(LAST + Duration::from_secs(1)).await;
        tokio::time::resume();
        let until = Instant::now() + Duration::from_secs(20);
        while runs() && Instant::now() < until {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        assert!(!runs());
    }

    #[tokio::test]
    async fn its_lines_go_to_who_takes_them() {
        let lines = Arc::new(Mutex::new(Vec::new()));
        let kept = Arc::clone(&lines);
        let told = reader("echo one >&2; echo two >&2; cat > /dev/null").told;
        let log: Place = Arc::new(move |line: &str| lock(&kept).push(line.to_owned()));
        let reader = Reader::logging(told, Some(log));
        let args = Map::new();
        let _talk = reader.ask(&question(&args)).await.unwrap();
        while lock(&lines).len() < 2 {
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
        let lines = lock(&lines);
        let said = lines
            .iter()
            .map(|line| serde_json::from_str::<Value>(line).unwrap());
        let said: Vec<_> = said.map(|line| line["msg"].clone()).collect();
        assert_eq!(said, ["one", "two"]);
    }
}
