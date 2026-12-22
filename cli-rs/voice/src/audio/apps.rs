//! What named apps play, on PipeWire: never a microphone, and never Jarvis itself.
//!
//! `pw-dump --monitor` tells what plays. Each playing stream of a named app gets a recorder of
//! its own, tied to it. A recorder's sound counts only while the graph shows that this stream,
//! and nothing else, feeds it. Whatever cannot be seen in the graph is not heard.
use super::platform::{Helper, NAME, read, tool};
use crate::{Frame, RATE, SAMPLES};
use serde_json::{Map, Value};
use std::{
    collections::{HashMap, HashSet, VecDeque},
    fs,
    io::{BufReader, Read},
    process::{Command, Stdio},
    sync::mpsc::{self, Receiver, RecvTimeoutError, Sender, SyncSender},
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

const MISSING: &str = "Hearing an app needs PipeWire with pw-cat and pw-dump.";
/// A recorder that lost its stream ends. It never moves on to the default microphone.
const TIED: &str = "{ node.dont-reconnect = true node.dont-fallback = true node.dont-move = true }";
const FRAME: Duration = Duration::from_millis((SAMPLES * 1000 / RATE) as u64);
/// A stream that sent nothing for this long is not waited for in the mix.
const ACTIVE: Duration = Duration::from_millis(500);
/// From this long without sound on, silence takes its place, so that a sentence or a request
/// ends although its stream did.
const GAP: Duration = Duration::from_millis(200);
/// Then nothing is sent until an app plays again.
const TAIL: Duration = Duration::from_secs(3);
/// How long a stream is left alone after its recorder ended or heard something else.
const AGAIN: Duration = Duration::from_secs(2);
/// Of `pw-dump` in a row, each followed by a pause twice as long.
const FAILURES: u32 = 5;

fn text(value: &Value) -> String {
    value
        .as_str()
        .map_or_else(|| value.to_string(), str::to_owned)
}

/// PipeWire's objects, by their ID.
#[derive(Default)]
struct Graph(HashMap<u64, Value>);

impl Graph {
    /// Take in one answer of `pw-dump --monitor`: each object as it is now, whole or in part, or
    /// without `info` once it is gone.
    fn apply(&mut self, answer: &Value) {
        for item in answer.as_array().into_iter().flatten() {
            let Some(id) = item["id"].as_u64() else {
                continue;
            };
            match item.get("info") {
                Some(Value::Null) => {
                    self.0.remove(&id);
                }
                Some(Value::Object(new)) => {
                    let known = self.0.entry(id).or_insert_with(|| Map::new().into());
                    if let Some(known) = known.as_object_mut() {
                        known.extend(new.clone());
                    }
                }
                _ => {}
            }
        }
    }
    /// A property of a node, or of the program it belongs to.
    fn names<'a>(&'a self, node: &'a Value, keys: &'a [&str]) -> impl Iterator<Item = &'a Value> {
        let client = node["props"]["client.id"]
            .as_u64()
            .and_then(|id| self.0.get(&id));
        [Some(node), client]
            .into_iter()
            .flatten()
            .flat_map(move |object| keys.iter().filter_map(|key| object["props"].get(*key)))
    }
    fn is_named(&self, node: &Value, apps: &[String]) -> bool {
        let names = [
            "application.process.binary",
            "application.name",
            "node.name",
        ];
        self.names(node, &names).any(|name| {
            let name = text(name).to_lowercase();
            apps.iter()
                .map(|app| app.trim().to_lowercase())
                .any(|app| !app.is_empty() && name.contains(&app))
        })
    }
    fn is_ours(&self, node: &Value, ours: &impl Fn(u32) -> bool) -> bool {
        node["props"]["node.name"] == NAME
            || self
                .names(node, &["application.process.id", "pipewire.sec.pid"])
                .any(|pid| text(pid).parse().is_ok_and(ours))
    }
    /// The serials of the streams that `apps` play now, without those of this program.
    fn playing(&self, apps: &[String], ours: impl Fn(u32) -> bool) -> HashSet<String> {
        self.0
            .values()
            .filter(|node| node["props"]["media.class"] == "Stream/Output/Audio")
            .filter(|node| node["state"] == "running")
            .filter(|node| self.is_named(node, apps) && !self.is_ours(node, &ours))
            .filter_map(|node| node["props"].get("object.serial").map(text))
            .collect()
    }
    /// The serials of everything that is linked into a stream of the process `pid`.
    fn feeds(&self, pid: u32) -> HashSet<String> {
        let clients: HashSet<_> = self
            .0
            .iter()
            .filter(|(_, object)| text(&object["props"]["pipewire.sec.pid"]) == pid.to_string())
            .map(|(id, _)| *id)
            .collect();
        let is_mine = |id: &Value| {
            id.as_u64()
                .and_then(|id| self.0.get(&id))
                .and_then(|node| node["props"]["client.id"].as_u64())
                .is_some_and(|client| clients.contains(&client))
        };
        self.0
            .values()
            .filter(|link| is_mine(&link["input-node-id"]))
            .map(|link| {
                let from = link["output-node-id"].as_u64();
                // A source that cannot be named is still a source, and no stream has this serial.
                from.and_then(|id| self.0.get(&id))
                    .map_or_else(String::new, |node| text(&node["props"]["object.serial"]))
            })
            .collect()
    }
}

/// Whether a process is this one or was started by it.
fn ours(pid: u32) -> bool {
    let own = std::process::id();
    let mut pid = pid;
    for _ in 0..32 {
        if pid == own {
            return true;
        }
        let parent = fs::read_to_string(format!("/proc/{pid}/stat"))
            .ok()
            // The name in front may hold spaces and brackets.
            .and_then(|stat| stat.rsplit_once(')')?.1.split(' ').nth(2)?.parse().ok());
        match parent {
            Some(parent) if parent > 1 => pid = parent,
            _ => return false,
        }
    }
    false
}

/// Adds the streams together. Recorders send several frames at once, each at its own moment, so
/// every stream has a queue. One that sends nothing holds the others up for `ACTIVE` at most.
#[derive(Default)]
struct Mix(HashMap<u64, Queue>);
struct Queue {
    frames: VecDeque<Frame>,
    heard: Instant,
}

impl Mix {
    fn add(&mut self, id: u64, frame: Frame, now: Instant, live: &[u64]) -> Vec<Frame> {
        let queue = self.0.entry(id).or_insert_with(|| Queue {
            frames: VecDeque::new(),
            heard: now,
        });
        queue.frames.push_back(frame);
        queue.heard = now;
        self.0.retain(|id, queue| {
            let recent = now.duration_since(queue.heard) < ACTIVE;
            !queue.frames.is_empty() || recent && live.contains(id)
        });
        let mut out = vec![];
        while !self.0.is_empty() {
            let late =
                |queue: &Queue| queue.frames.len() as u128 * FRAME.as_millis() > ACTIVE.as_millis();
            let whole = self.0.values().all(|queue| !queue.frames.is_empty());
            if !whole && !self.0.values().any(late) {
                break;
            }
            out.push(self.sum());
            // One that is gone gives what it had left, and then nobody waits for it.
            self.0
                .retain(|id, queue| !queue.frames.is_empty() || live.contains(id));
        }
        out
    }
    /// The next frame of every stream that has one.
    fn sum(&mut self) -> Frame {
        let mut total = [0i32; SAMPLES];
        for frame in self.0.values_mut().filter_map(|q| q.frames.pop_front()) {
            for (sum, bytes) in total.iter_mut().zip(frame.as_chunks::<2>().0) {
                *sum += i32::from(i16::from_le_bytes(*bytes));
            }
        }
        let mut frame = [0; 2 * SAMPLES];
        for (bytes, sum) in frame.as_chunks_mut::<2>().0.iter_mut().zip(total) {
            *bytes = (sum.clamp(i16::MIN.into(), i16::MAX.into()) as i16).to_le_bytes();
        }
        frame
    }
}

enum Event {
    Graph(Value),
    /// `pw-dump` with this number ended.
    Blind(u64),
    Sound(u64, Box<Frame>),
    /// The recorder with this number ended.
    Ended(u64),
    Stop,
}

/// A program and the thread that reads it. Dropping it ends both.
struct Reader {
    id: u64,
    program: Option<Helper>,
    thread: Option<JoinHandle<()>>,
}

impl Reader {
    fn start(
        id: u64,
        mut command: Command,
        work: impl FnOnce(Box<dyn Read + Send>) + Send + 'static,
    ) -> Option<Self> {
        let mut program = Helper(command.stdout(Stdio::piped()).spawn().ok()?);
        let output = program.0.stdout.take()?;
        let thread = thread::Builder::new()
            .spawn(move || work(Box::new(output)))
            .ok()?;
        Some(Self {
            id,
            program: Some(program),
            thread: Some(thread),
        })
    }
    fn pid(&self) -> u32 {
        self.program.as_ref().map_or(0, |program| program.0.id())
    }
}

impl Drop for Reader {
    fn drop(&mut self) {
        // Ending the program closes its pipe, on which the thread waits.
        self.program.take();
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

struct Recorder {
    /// Of the stream it is tied to.
    serial: String,
    reader: Reader,
    /// The graph shows that this stream alone feeds it.
    verified: bool,
}

type Watch = Box<dyn Fn() -> Option<Command> + Send>;
/// Records the stream with this serial.
type Record = Box<dyn Fn(&str) -> Option<Command> + Send>;
/// The programs that are started. A test puts others in their place.
struct Programs {
    pause: Duration,
    watch: Watch,
    record: Record,
}

impl Programs {
    fn of_pipewire() -> Result<Self, String> {
        let watch = tool("pw-dump").ok_or(MISSING)?;
        let record = tool("pw-cat").ok_or(MISSING)?;
        Ok(Self {
            pause: Duration::from_millis(500),
            watch: Box::new(move || {
                let mut command = Command::new(&watch);
                command.args(["--monitor", "--no-colors"]);
                Some(quiet(command))
            }),
            record: Box::new(move |serial| {
                let mut command = Command::new(&record);
                command
                    .args(["--record", "--raw", "--channels=1", "--format=s16"])
                    .arg(format!("--rate={RATE}"))
                    .args(["--latency=32ms", "--target", serial, "-P", TIED, "-"]);
                Some(quiet(command))
            }),
        })
    }
}

fn quiet(mut command: Command) -> Command {
    command.stdin(Stdio::null()).stderr(Stdio::null());
    command
}

struct Tap {
    apps: Vec<String>,
    programs: Programs,
    ours: Box<dyn Fn(u32) -> bool + Send>,
    events: Sender<Event>,
    graph: Graph,
    watcher: Option<Reader>,
    /// The number of the watcher that counts. One that was stopped says nothing any more.
    watching: u64,
    failures: u32,
    /// When to look at the graph again after it was lost.
    look_at: Option<Instant>,
    recorders: Vec<Recorder>,
    /// Streams that are left alone until then.
    held: HashMap<String, Instant>,
    numbers: u64,
}

impl Tap {
    fn number(&mut self) -> u64 {
        self.numbers += 1;
        self.numbers
    }
    fn watch(&mut self) {
        let (id, events) = (self.number(), self.events.clone());
        self.watching = id;
        let command = (self.programs.watch)();
        self.watcher = command.and_then(|command| {
            Reader::start(id, command, move |output| {
                let answers = serde_json::Deserializer::from_reader(BufReader::new(output));
                for answer in answers.into_iter().map_while(Result::ok) {
                    if events.send(Event::Graph(answer)).is_err() {
                        return;
                    }
                }
                let _ = events.send(Event::Blind(id));
            })
        });
        if self.watcher.is_none() {
            let _ = self.events.send(Event::Blind(id));
        }
    }
    fn record(&mut self, serial: String, now: Instant) {
        let (id, events) = (self.number(), self.events.clone());
        let command = (self.programs.record)(&serial);
        let reader = command.and_then(|command| {
            Reader::start(id, command, move |output| {
                read(output, |frame| {
                    events.send(Event::Sound(id, Box::new(frame))).is_ok()
                });
                let _ = events.send(Event::Ended(id));
            })
        });
        match reader {
            Some(reader) => self.recorders.push(Recorder {
                serial,
                reader,
                verified: false,
            }),
            None => {
                self.held.insert(serial, now + AGAIN);
            }
        }
    }
    /// Record what the graph says plays, and drop every recorder that hears anything else.
    fn follow(&mut self, now: Instant) {
        self.held.retain(|_, until| *until > now);
        let playing = self.graph.playing(&self.apps, &self.ours);
        let (graph, held) = (&self.graph, &mut self.held);
        self.recorders.retain_mut(|recorder| {
            let feeds = graph.feeds(recorder.reader.pid());
            recorder.verified = !feeds.is_empty();
            if feeds.iter().any(|serial| *serial != recorder.serial) {
                held.insert(recorder.serial.clone(), now + AGAIN);
                return false;
            }
            playing.contains(&recorder.serial)
        });
        for serial in playing {
            let known = self.recorders.iter().any(|r| r.serial == serial);
            if !known && !self.held.contains_key(&serial) {
                self.record(serial, now);
            }
        }
    }
    fn lose_the_graph(&mut self, now: Instant) {
        self.recorders.clear();
        self.graph = Graph::default();
        self.watcher = None;
        self.watching = 0;
        self.failures += 1;
        self.look_at = Some(now + self.programs.pause * (1 << self.failures.min(FAILURES)));
    }
    /// Send what is heard on, until told to stop, nobody takes it or PipeWire stays away.
    fn run(mut self, events: &Receiver<Event>, tx: &SyncSender<Frame>) {
        let mut mix = Mix::default();
        // Until when there is sound, and when the last was real.
        let mut sent: Option<Instant> = None;
        let mut real: Option<Instant> = None;
        self.watch();
        loop {
            let event = events.recv_timeout(if sent.is_some() {
                FRAME
            } else {
                self.programs.pause
            });
            let now = Instant::now();
            match event {
                Ok(Event::Stop) | Err(RecvTimeoutError::Disconnected) => return,
                Ok(Event::Graph(answer)) => {
                    self.failures = 0;
                    self.graph.apply(&answer);
                    self.follow(now);
                }
                Ok(Event::Blind(id)) => {
                    if id == self.watching {
                        self.lose_the_graph(now);
                        if self.failures > FAILURES {
                            return;
                        }
                    }
                }
                Ok(Event::Sound(id, frame)) => {
                    let live: Vec<_> = self.recorders.iter().filter(|r| r.verified).collect();
                    let live: Vec<_> = live.iter().map(|r| r.reader.id).collect();
                    if live.contains(&id) {
                        for frame in mix.add(id, *frame, now, &live) {
                            if tx.try_send(frame).is_err() {
                                return;
                            }
                        }
                        (sent, real) = (Some(now), Some(now));
                    }
                }
                Ok(Event::Ended(id)) => {
                    if let Some(at) = self.recorders.iter().position(|r| r.reader.id == id) {
                        let ended = self.recorders.swap_remove(at);
                        self.held.insert(ended.serial, now + AGAIN);
                    }
                }
                Err(RecvTimeoutError::Timeout) => {}
            }
            if self.held.values().any(|until| *until <= now) {
                self.follow(now);
            }
            if self.look_at.is_some_and(|at| at <= now) {
                self.look_at = None;
                self.watch();
            }
            let (Some(last), Some(was_real)) = (sent, real) else {
                continue;
            };
            if now.duration_since(was_real) >= TAIL {
                sent = None;
            } else if now.duration_since(was_real) >= GAP {
                let missing = now.duration_since(last).as_millis() / FRAME.as_millis();
                for _ in 0..missing {
                    if tx.try_send([0; 2 * SAMPLES]).is_err() {
                        return;
                    }
                }
                sent = Some(last + FRAME * missing as u32);
            }
        }
    }
}

/// Ends the recorders when dropped.
pub(crate) struct Input {
    events: Sender<Event>,
    tap: Option<JoinHandle<()>>,
}

impl Drop for Input {
    fn drop(&mut self) {
        let _ = self.events.send(Event::Stop);
        if let Some(tap) = self.tap.take() {
            let _ = tap.join();
        }
    }
}

pub(crate) fn record(apps: &[String], tx: SyncSender<Frame>) -> Result<Input, String> {
    start(apps, Programs::of_pipewire()?, Box::new(ours), tx)
}

fn start(
    apps: &[String],
    programs: Programs,
    ours: Box<dyn Fn(u32) -> bool + Send>,
    tx: SyncSender<Frame>,
) -> Result<Input, String> {
    let (events, inbox) = mpsc::channel();
    let tap = Tap {
        apps: apps.to_vec(),
        programs,
        ours,
        events: events.clone(),
        graph: Graph::default(),
        watcher: None,
        watching: 0,
        failures: 0,
        look_at: None,
        recorders: vec![],
        held: HashMap::new(),
        numbers: 0,
    };
    let tap = thread::Builder::new()
        .name("jarvis-apps".into())
        .spawn(move || tap.run(&inbox, &tx))
        .map_err(|_| "Could not start hearing the app.")?;
    Ok(Input {
        events,
        tap: Some(tap),
    })
}

#[cfg(test)]
#[path = "apps_tests.rs"]
mod tests;
