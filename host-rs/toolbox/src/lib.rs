//! Jarvis's tools in the process that asks for them.
//!
//! A [`Toolbox`] runs calls and holds what outlives one: what each conversation's web and Spotify calls
//! remember, commands in the background, the one download at a time, and the saving of a renewed login.
//! Reminders, memories, notes and artifacts are files, which the calls lock. `jarvis-tools` serves a
//! toolbox over a socket; a Rust program uses its own:
//!
//! ```no_run
//! # use std::{sync::Arc, time::Duration};
//! # use jarvis_system::scope::Stop;
//! # use jarvis_toolbox::{Call, Caller, Place, Toolbox};
//! # use jarvis_tools_web::wire::Wire;
//! # fn example(log: jarvis_program::log::Place, wire: Arc<dyn Wire>, caller: Arc<dyn Caller>, is_over: &dyn Fn() -> bool) -> std::io::Result<()> {
//! let toolbox = Toolbox::new(Place::here("/usr/lib/jarvis/jarvis-tools", Some(log)), wire)?;
//! let stop = Stop::default();
//! let call = Call {
//!     request: "0f3c5a7e".into(),
//!     session: "one conversation".into(),
//!     name: "calculate".into(),
//!     args: serde_json::json!({"expression": "6 * 7"}),
//!     setting: serde_json::Value::Null,
//! };
//! let mut running = toolbox.begin(call, &stop, caller);
//! let ended = loop {
//!     match running.wait(Duration::from_millis(100)) {
//!         Ok(ended) => break ended,
//!         Err(goes_on) => running = goes_on,
//!     }
//!     if is_over() {
//!         stop.set(); // and it answers soon
//!     }
//! };
//! # Ok(())
//! # }
//! ```
//!
//! # What an answer means
//!
//! The answer is the JSON that `jarvis_host/toolprogram.py` gets too. `null`: there is no such call, or
//! its arguments or setting cannot be read, and nothing was done. `{}`: it failed inside, and what it did
//! until then is not known. [`Lost::Panicked`] says the same. A call that was cancelled has no answer.
//!
//! # What the caller must do
//!
//! - **Decide.** Whether a call may run is asked before it (`jarvis-gate`), and what it may reach goes in
//!   its setting. A toolbox runs what it is given.
//! - **Name a program that calls [`helped`] first thing in its `main`**, as `jarvis-tools` does:
//!   [`Place::program`] is started for the sandbox of a download and for the regular expressions of a
//!   search. It may be this very program, by `/proc/self/exe`.
//! - **Unwind.** A panic ends its own call and no other, which a profile with `panic = "abort"` undoes. A
//!   panic's message may hold part of a request, so call `jarvis_program::quiet_panics` at the start.
//! - **Say where the log goes.** Each line that a call writes is given to [`Place::log`], a panic's too once
//!   the panics are quiet. `None` is the standard error, which only a program that Jarvis starts has for it: to
//!   a user's own command it is their terminal. The level is the process's (`jarvis_program::log::set_level`).
//! - **Keep the [`Caller`] apart from the toolbox.** A call holds its caller until it ends, so a caller
//!   that owned the toolbox would have it dropped by its own work, which then waits for itself.
//! - **Name the scopes.** The `unit` of a command is the caller's and must be the only one of its name.
//! - **Drop it before the process ends.** Dropping stops every call and waits until the commands and
//!   sandboxes are gone with their folders, renewed logins are saved and the threads have ended. After
//!   [`LAST`] it waits no more: a read that hangs in Linux itself can be ended by nobody, and leaves its
//!   thread. What the user had opened (a program, a page) goes on.
//!
//! # What two of them share
//!
//! Nothing of a conversation. In common are tables that never change, the log's level, and the lists of
//! reads that hang (`jarvis-tools-processes`, `jarvis-disks`), so that none is begun twice.

mod answer;
mod documents;
pub mod lookups;
mod memory;
pub mod switching;
#[cfg(test)]
mod tests;

use std::{
    collections::HashMap,
    io,
    path::PathBuf,
    pin::Pin,
    process::ExitCode,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    task::{Context, Poll, Wake, Waker},
    thread::{self, Thread},
    time::{Duration, Instant},
};

use jarvis_program::{log, request};
use jarvis_system::scope::{Runner, Stop, Systemd};
use jarvis_tools_media::{Media, bridge};
use jarvis_tools_pc::{apart, commands::Commands};
use jarvis_tools_processes::Pc;
use jarvis_tools_spotify::{Spotify, world::World};
use jarvis_tools_web::{Web, page::Gate, wire::Wire};
use serde_json::Value;
use tokio::{
    runtime::{Builder, Handle, Runtime},
    sync::Semaphore,
    task::{AbortHandle, JoinHandle},
    time::timeout,
};

/// Calls that run side by side. More wait for their turn.
const AT_ONCE: usize = 32;
/// How long a toolbox that is dropped waits for its work to end.
pub const LAST: Duration = Duration::from_secs(60);

/// What the tools need of the computer, next to the network.
pub struct Place {
    /// Where Linux lists this PC's own networks.
    pub networks: PathBuf,
    pub world: Arc<dyn World>,
    pub runner: Arc<dyn Runner>,
    pub pc: Arc<dyn Pc>,
    /// A program that does what [`helped`] does, started for that.
    pub program: PathBuf,
    /// Where the lines of the log go. Without it that is the standard error.
    pub log: Option<log::Place>,
}

impl Place {
    /// This computer itself.
    pub fn here(program: impl Into<PathBuf>, log: Option<log::Place>) -> Self {
        Self {
            networks: "/proc/net".into(),
            world: Arc::new(jarvis_tools_spotify::world::Computer::default()),
            runner: Arc::new(Systemd),
            pc: Arc::new(jarvis_tools_processes::Computer),
            program: program.into(),
            log,
        }
    }
}

/// Does what [`Place::program`] is started for, when the command line says so: `bridge <folder> <port>
/// <socket>` in the sandbox of a download, and `match` for the regular expression of a search.
pub fn helped() -> Option<ExitCode> {
    // A command line with a word that is no text is somebody else's.
    let args: Option<Vec<String>> = std::env::args_os()
        .skip(1)
        .map(|word| word.into_string().ok())
        .collect();
    let args = args?;
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let (ran, failed) = match args[..] {
        ["bridge", folder, port, socket] => {
            let port = port.parse().ok();
            let ran =
                port.and_then(|port| bridge::run(folder.as_ref(), port, socket.as_ref()).ok());
            (ran, "the bridge of a download could not run")
        }
        [apart::COMMAND] => {
            let ran = apart::run().ok().map(|()| ExitCode::SUCCESS);
            (ran, "the matcher of a search could not go on")
        }
        _ => return None,
    };
    Some(ran.unwrap_or_else(|| jarvis_program::failed(failed)))
}

/// Who a call is made for. It is asked back while the call runs: whether a redirect may be followed, what
/// is said in a piece of sound, how names sound, whether a new login may be saved, what a look-up needs,
/// whether a switch may go on.
pub trait Caller:
    Gate
    + jarvis_tools_media::Caller
    + jarvis_tools_spotify::Caller
    + lookups::Caller
    + switching::Caller
{
}
impl<T> Caller for T where
    T: Gate
        + jarvis_tools_media::Caller
        + jarvis_tools_spotify::Caller
        + lookups::Caller
        + switching::Caller
{
}

/// One call of a tool.
pub struct Call {
    /// What the log calls the request it is made for.
    pub request: String,
    /// The conversation. Calls that name the same one share cookies, connections and the like.
    pub session: String,
    pub name: String,
    pub args: Value,
    pub setting: Value,
}

/// Why a call has no answer.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Lost {
    /// Nobody waited for it any more.
    Cancelled,
    /// It failed inside, and what it did until then is not known.
    Panicked,
}

/// A call under way. It is cancelled when this is dropped.
pub struct Running {
    work: JoinHandle<Value>,
    canceller: Canceller,
}

/// Cancels a call: what it started is ended, and it has no answer.
#[derive(Clone)]
pub struct Canceller {
    work: AbortHandle,
    stop: Stop,
}

impl Canceller {
    pub fn cancel(&self) {
        self.stop.set();
        self.work.abort();
    }
}

impl Running {
    pub fn canceller(&self) -> Canceller {
        self.canceller.clone()
    }

    /// Waits for that long, without a runtime, and gives the call back when it still goes on.
    pub fn wait(mut self, time: Duration) -> Result<Result<Value, Lost>, Self> {
        let until = Instant::now() + time;
        let waker = Waker::from(Arc::new(Unpark(thread::current())));
        loop {
            if let Poll::Ready(ended) = Pin::new(&mut self).poll(&mut Context::from_waker(&waker)) {
                return Ok(ended);
            }
            let left = until.saturating_duration_since(Instant::now());
            if left.is_zero() {
                return Err(self);
            }
            thread::park_timeout(left);
        }
    }
}

impl Future for Running {
    type Output = Result<Value, Lost>;

    fn poll(mut self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<Self::Output> {
        Pin::new(&mut self.work).poll(context).map_err(|error| {
            if error.is_cancelled() {
                Lost::Cancelled
            } else {
                Lost::Panicked
            }
        })
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.canceller.cancel();
    }
}

struct Unpark(Thread);

impl Wake for Unpark {
    fn wake(self: Arc<Self>) {
        self.0.unpark();
    }
}

/// What the tools remember for one conversation.
#[derive(Default)]
struct Session {
    web: jarvis_tools_web::Session,
    spotify: jarvis_tools_spotify::Session,
    links: lookups::Now,
}

/// The tools, and what outlives one call of them.
pub struct Toolbox {
    held: Arc<Held>,
    tasks: Handle,
    /// Its own, so that a drop can wait for all that runs on it. There until then.
    runtime: Option<Runtime>,
}

struct Held {
    web: Web,
    spotify: Spotify,
    media: Media,
    commands: Commands,
    pc: Arc<dyn Pc>,
    program: PathBuf,
    turns: Semaphore,
    sessions: Mutex<HashMap<String, Arc<Session>>>,
    under_way: Mutex<UnderWay>,
}

/// The calls that have not ended, by their number.
#[derive(Default)]
struct UnderWay {
    begun: u64,
    calls: HashMap<u64, Canceller>,
}

/// Takes a call off the list when it ends, in whatever way.
struct Entry {
    held: Arc<Held>,
    number: u64,
}

impl Drop for Entry {
    fn drop(&mut self) {
        lock(&self.held.under_way).calls.remove(&self.number);
    }
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Held {
    async fn finish(&self) {
        // Taken off first: one that ends at once wants the list itself.
        let calls = std::mem::take(&mut lock(&self.under_way).calls);
        calls.values().for_each(Canceller::cancel);
        tokio::join!(
            self.spotify.finish(),
            self.media.finish(),
            self.commands.finish(),
        );
    }
}

impl Toolbox {
    /// Reaches the network through `wire`, and starts two threads.
    pub fn new(place: Place, wire: Arc<dyn Wire>) -> io::Result<Self> {
        let runtime = Builder::new_multi_thread()
            .worker_threads(2)
            .thread_name("jarvis-toolbox")
            .on_thread_start(move || log::write_to(place.log.clone()))
            .enable_all()
            .build()?;
        let held = Held {
            web: Web::new(wire.clone(), &place.networks),
            spotify: Spotify::new(wire.clone(), place.world),
            commands: Commands::new(place.runner.clone()),
            media: Media::new(wire, place.networks, place.runner, &place.program),
            pc: place.pc,
            program: place.program,
            turns: Semaphore::new(AT_ONCE),
            sessions: Mutex::default(),
            under_way: Mutex::default(),
        };
        Ok(Self {
            held: Arc::new(held),
            tasks: runtime.handle().clone(),
            runtime: Some(runtime),
        })
    }

    /// Begins a call. Once `stop` is set, the call ends what it started and answers. The same `stop` may
    /// serve all calls of a request.
    pub fn begin(&self, call: Call, stop: &Stop, caller: Arc<dyn Caller>) -> Running {
        let mut sessions = lock(&self.held.sessions);
        let session = sessions.entry(call.session.clone()).or_default().clone();
        drop(sessions);
        let (stop, held) = (stop.within(), self.held.clone());
        let mut under_way = lock(&self.held.under_way);
        under_way.begun += 1;
        let number = under_way.begun;
        let entry = Entry { held, number };
        let its = stop.clone();
        let work = self.tasks.spawn(async move {
            let request = call.request.clone();
            let work = entry.held.answer(call, &session, its, caller);
            request::within(&request, work).await
        });
        let canceller = Canceller {
            work: work.abort_handle(),
            stop,
        };
        // It cannot be off the list before it is on it: that waits for the lock.
        under_way.calls.insert(number, canceller.clone());
        Running { work, canceller }
    }

    /// Where its calls run, for work of a caller that waits as they do.
    pub fn tasks(&self) -> &Handle {
        &self.tasks
    }

    /// Lets go of what a conversation's web and Spotify calls remember. Its commands in the background go
    /// on until the call `stop_commands`.
    pub fn forget(&self, session: &str) {
        lock(&self.held.sessions).remove(session);
    }

    /// The names of the conversations that something is remembered for.
    pub fn remembers(&self) -> Vec<String> {
        lock(&self.held.sessions).keys().cloned().collect()
    }

    /// Cancels every call, and waits as long as it takes until renewed logins are saved, and the commands
    /// and sandboxes are gone with their folders. Begin nothing after it.
    pub async fn finish(&self) {
        self.held.finish().await;
    }
}

impl Drop for Toolbox {
    fn drop(&mut self) {
        let (held, runtime) = (&self.held, &mut self.runtime);
        let end = || {
            let Some(runtime) = runtime.take() else {
                return;
            };
            let until = Instant::now() + LAST;
            let _ = runtime.block_on(async { timeout(LAST, held.finish()).await });
            runtime.shutdown_timeout(until.saturating_duration_since(Instant::now()));
        };
        // A thread of another runtime may not wait for this one, but it may wait for a thread.
        thread::scope(|scope| {
            let _ = thread::Builder::new().spawn_scoped(scope, end);
        });
        if let Some(runtime) = self.runtime.take() {
            runtime.shutdown_background(); // there was no thread to be had
        }
    }
}
