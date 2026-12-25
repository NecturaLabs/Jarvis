//! The work of a request, which the Python server still does (`webchat/turn_worker.py`): this program
//! asks for it on a socket of its own, and keeps the line, the events and the words added meanwhile. The
//! worker in turn has the engine's part of a reply done here ([`super::engine`]).
//!
//! Both sides write lines of JSON at any time, each with a `say`. The Python server waits for this
//! program in two places, a turn of the model and a checkpoint. Neither answer may ever need one from
//! there, or both would wait (ADR 0070).
//!
//! Each side shows now and then that it is there. One that says or takes nothing for `SILENT` hangs, and
//! is left as if it had ended. The work itself may take as long as it needs.

use std::{io, path::Path, sync::Arc, time::Duration};

use jarvis_contracts::{CHOICES, Json, LIMITS};
use jarvis_model::spent::Spent;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, value::RawValue};
use tokio::{
    io::{AsyncBufReadExt as _, AsyncWriteExt as _, BufReader},
    net::{
        UnixStream,
        unix::{OwnedReadHalf, OwnedWriteHalf},
    },
    task::block_in_place,
    time::{Instant, Interval, MissedTickBehavior, interval_at, timeout, timeout_at},
};

use super::{
    engine::{self, Engaged, Engines},
    inbox::{Inbox, Steer},
    line::{Calls, Stop, Ticket, Told},
};

const ENDS: [&str; 3] = CHOICES.at("run_end").names();
const WORK: Json = LIMITS.at("work");
/// How often this side shows that it is there.
const PING: Duration = Duration::from_millis(WORK.at("sign_ms").whole() as u64);
const SILENT: Duration = Duration::from_millis(WORK.at("silence_ms").whole() as u64);
/// The longest line of a worker. A whole chat with its pictures and a checkpoint is far below it.
const LONGEST_LINE: usize = 512 * 1024 * 1024;

/// What is asked for.
#[derive(Serialize)]
#[serde(tag = "do", rename_all = "snake_case")]
pub enum Asked<'a> {
    /// The reply to a message.
    Reply(Message<'a>),
    /// A message that says to sum its chat up.
    Command(Message<'a>),
    /// Saving a message that was stopped in the line. Another may have been sent in its place. The
    /// answer says whether there was a reason to.
    Keep {
        #[serde(flatten)]
        message: Message<'a>,
        replaced: bool,
    },
    /// Summing a chat up for the page's button. The answer is the one the page gets.
    Compact {
        profile: &'a str,
        /// The number that the worker asks the engine with.
        request: &'a str,
        chat: &'a str,
        focus: &'a str,
    },
    /// The name of a new chat, or its end without one. The answer is false when it was stopped.
    Title {
        profile: &'a str,
        request: &'a str,
        #[serde(flatten)]
        title: &'a Title,
        infers: bool,
    },
    /// What a restart left of a request, once the work for it has ended: how to go on, the chat that
    /// has its reply, or null for nothing.
    Recover { profile: &'a str, file: &'a Path },
}

/// A message, as its reply is made.
#[derive(Clone, Copy, Serialize)]
pub struct Message<'a> {
    pub profile: &'a str,
    /// What the run's own file has.
    pub meta: &'a RawValue,
    /// The chat was there before.
    pub known: bool,
    pub words: &'a str,
    /// The recording it was spoken in, or "".
    pub clip: &'a str,
    pub speak: bool,
    pub opus: bool,
    pub waited_s: f64,
    /// Where `meta` is kept, and its events up to `seq`.
    pub file: Option<&'a Path>,
    pub events: Option<&'a Path>,
    pub seq: u64,
    /// A restart cut it.
    pub goes_on: bool,
}

/// A new chat that wants a name, until a time in nanoseconds.
#[derive(Debug, Deserialize, PartialEq, Serialize)]
pub struct Title {
    pub chat: String,
    pub until: i64,
    pub words: String,
    pub reply: String,
}

/// The reply is sent, and may still be spoken.
#[derive(Debug, Deserialize, PartialEq)]
pub struct Over {
    /// How long the parts of it took, unless nothing was made.
    pub timings: Option<Map<String, Value>>,
    /// The kind of error that ended it, or "".
    pub failed: String,
    #[serde(flatten)]
    pub cost: Cost,
}

/// What a piece of work used, which counts against its account's limits.
#[derive(Clone, Copy, Debug, Default, Deserialize, PartialEq)]
#[serde(default)]
pub struct Cost {
    pub spent: Spent,
    /// The bytes by which the workspace grew.
    pub written: i64,
}

/// What the worker says.
enum Said {
    Event(Event),
    Want,
    Gives,
    Leaves,
    Checkpoint(Checkpoint),
    Reads,
    Ending,
    Title(Title),
    Answer(Value),
    Over(Over),
    /// It asks for the engine's part of the reply.
    Engine(Box<Engine>),
    /// It took the last checkpoint of the engine.
    Took,
    /// Its answer about a video that the engine's tools watch.
    Watched(Map<String, Value>),
    End,
    /// It only shows that it is there.
    Here,
}

#[derive(Deserialize)]
struct Event {
    kind: String,
    values: Map<String, Value>,
}

#[derive(Deserialize)]
struct Engine {
    asked: engine::Asked,
    server: Box<RawValue>,
}

#[derive(Deserialize)]
struct Watched {
    answer: Map<String, Value>,
}

#[derive(Deserialize)]
struct Checkpoint {
    at: u64,
    state: Box<RawValue>,
}

/// What the worker is told.
#[derive(Serialize)]
#[serde(tag = "say", rename_all = "snake_case")]
enum Tells<'a> {
    Turn,
    Ahead { count: usize },
    Steer(&'a Steer),
    Kept { at: u64 },
    Stop(Told),
    Here,
}

fn pings() -> Interval {
    let mut pings = interval_at(Instant::now() + PING, PING);
    pings.set_missed_tick_behavior(MissedTickBehavior::Delay);
    pings
}

/// What is done with a request's events. None of it may ask the Python server and wait.
pub trait Hears {
    fn event(&mut self, kind: &str, values: Map<String, Value>);
    /// Returns once it is on disk, or cannot be: the worker waits for that.
    fn checkpoint(&mut self, state: Box<RawValue>) -> impl Future<Output = ()> + Send;
    fn title(&mut self, title: Title);
    /// A restart cuts the request: its pages hear nothing more of it, and the next start goes on.
    fn cut(&mut self);
}

/// Nobody follows the work: there is no page that shows its events.
struct Nobody;

impl Hears for Nobody {
    fn event(&mut self, _kind: &str, _values: Map<String, Value>) {}
    async fn checkpoint(&mut self, _state: Box<RawValue>) {}
    fn title(&mut self, _title: Title) {}
    fn cut(&mut self) {}
}

/// How a piece of work ended.
enum Done {
    Over(Over),
    Answer(Value),
}

/// One piece of work under way. When this is dropped the worker stops, and saves nothing.
pub struct Work {
    lines: BufReader<OwnedReadHalf>,
    out: OwnedWriteHalf,
    /// The line that is read.
    line: Vec<u8>,
    longest: usize,
    /// When the worker last said something.
    heard: Instant,
    /// What the engine used of a request whose worker was lost before it could say so.
    pub uncounted: Spent,
}

impl Work {
    pub async fn begin(socket: UnixStream, asked: &Asked<'_>) -> io::Result<Self> {
        let (lines, out) = socket.into_split();
        let mut work = Self {
            lines: BufReader::new(lines),
            out,
            line: Vec::new(),
            longest: LONGEST_LINE,
            heard: Instant::now(),
            uncounted: Spent::default(),
        };
        work.write(asked).await?;
        Ok(work)
    }

    async fn write(&mut self, said: &impl Serialize) -> io::Result<()> {
        let mut line = serde_json::to_vec(said)?;
        line.push(b'\n');
        match timeout(SILENT, self.out.write_all(&line)).await? {
            // It ended. What it said before that is still to be read, and tells how.
            Err(error) if is_gone(&error) => Ok(()),
            written => written,
        }
    }

    /// The next line that says more than that the worker is there. Whoever stops waiting for it loses
    /// nothing.
    async fn hear(&mut self) -> io::Result<Said> {
        loop {
            let piece = timeout_at(self.heard + SILENT, self.lines.fill_buf()).await??;
            if piece.is_empty() {
                return Err(io::ErrorKind::UnexpectedEof.into()); // it ended, or its process did
            }
            self.heard = Instant::now();
            let end = piece.iter().position(|byte| *byte == b'\n');
            let taken = end.map_or(piece.len(), |end| end + 1);
            if self.line.len() + taken > self.longest {
                return Err(io::ErrorKind::InvalidData.into());
            }
            self.line.extend_from_slice(&piece[..taken]);
            self.lines.consume(taken);
            if end.is_none() {
                continue;
            }
            let said = read(&self.line);
            self.line.clear();
            if !matches!(said, Ok(Said::Here)) {
                return said;
            }
        }
    }

    /// Does what a request's worker asks until its reply is made. `rest` is what comes after that.
    pub async fn run(
        &mut self,
        ticket: &Ticket,
        inbox: &Inbox,
        hears: &mut impl Hears,
        engines: &Engines,
    ) -> io::Result<Over> {
        match self.works(ticket, inbox, hears, engines, false).await? {
            Done::Over(over) => Ok(over),
            Done::Answer(_) => Err(io::ErrorKind::InvalidData.into()),
        }
    }

    /// Has a chat summed up, for which the worker asks the engine as for a reply. What the page gets.
    pub async fn sums_up(&mut self, ticket: &Ticket, engines: &Engines) -> io::Result<Value> {
        let inbox = Inbox::default(); // Nothing is added to it.
        match self
            .works(ticket, &inbox, &mut Nobody, engines, true)
            .await?
        {
            Done::Answer(answer) => Ok(answer),
            Done::Over(_) => Err(io::ErrorKind::InvalidData.into()),
        }
    }

    async fn works(
        &mut self,
        ticket: &Ticket,
        inbox: &Inbox,
        hears: &mut impl Hears,
        engines: &Engines,
        is_answered: bool,
    ) -> io::Result<Done> {
        let mut engaged = None;
        let follows = self.follow(ticket, inbox, hears, engines, &mut engaged, is_answered);
        let done = follows.await;
        if let Some(engaged) = engaged {
            self.uncounted = engaged.end().await; // Nobody is left to hear of it.
        }
        done
    }

    async fn follow<'a>(
        &mut self,
        ticket: &Ticket,
        inbox: &'a Inbox,
        hears: &mut impl Hears,
        engines: &Engines,
        engaged: &mut Option<Engaged<'a>>,
        is_answered: bool,
    ) -> io::Result<Done> {
        let (mut is_stopped, mut wants, mut ahead) = (false, false, None);
        let mut has_begun = false;
        let mut pings = pings();
        loop {
            tokio::select! {
                biased;
                _ = pings.tick() => self.write(&Tells::Here).await?,
                () = ticket.stop.wait(), if !is_stopped => {
                    is_stopped = true;
                    let told = ticket.told();
                    if told.cut {
                        hears.cut(); // before the worker can say that it stopped
                    }
                    if let Some(engaged) = engaged {
                        engaged.stop();
                    }
                    self.write(&Tells::Stop(told)).await?;
                }
                () = ticket.turn(), if wants => {
                    (wants, ahead) = (false, None);
                    self.write(&Tells::Turn).await?;
                }
                count = ticket.moved(ahead), if wants => {
                    ahead = Some(count);
                    self.write(&Tells::Ahead { count }).await?;
                }
                told = next(engaged) => match told {
                    Some(told) => self.write(&told).await?,
                    None => {
                        if let Some(ended) = engaged.take() {
                            self.uncounted = ended.spent;
                        }
                    }
                },
                steers = inbox.next(), if engaged.is_none() => {
                    for steer in &steers {
                        self.write(&Tells::Steer(steer)).await?;
                    }
                }
                said = self.hear() => match said? {
                    Said::Event(event) => {
                        note(&event, ticket, inbox);
                        let is_end = ENDS.contains(&event.kind.as_str());
                        hears.event(&event.kind, event.values);
                        if is_end {
                            ticket.over();
                        }
                    }
                    Said::Want => {
                        ticket.want();
                        wants = true;
                    }
                    Said::Gives => ticket.done(),
                    Said::Leaves => {
                        ticket.leaves();
                        wants = false;
                    }
                    Said::Checkpoint(Checkpoint { at, state }) => {
                        hears.checkpoint(state).await;
                        self.write(&Tells::Kept { at }).await?;
                        if let Some(engaged) = engaged {
                            engaged.saved();
                        }
                    }
                    Said::Reads => inbox.read(),
                    Said::Ending => ticket.ends(),
                    Said::Title(title) => hears.title(title),
                    Said::Over(over) => return Ok(Done::Over(over)),
                    Said::Answer(answer) if is_answered => return Ok(Done::Answer(answer)),
                    Said::Engine(asked) if !has_begun && asked.asked.is_for(ticket) => {
                        has_begun = true; // What a request does is not done twice.
                        let turns = Arc::new(ticket.calls());
                        let began = begin(engines, *asked, turns, inbox, ticket.stop.clone());
                        *engaged = Some(began.map_err(|_| io::ErrorKind::InvalidData)?);
                    }
                    Said::Took => {
                        if engaged.as_mut().is_some_and(|engaged| !engaged.kept()) {
                            return Err(io::ErrorKind::InvalidData.into());
                        }
                    }
                    Said::Watched(answer) => {
                        if let Some(engaged) = engaged {
                            engaged.watched(answer);
                        }
                    }
                    Said::Engine(_) | Said::Answer(_) | Said::End | Said::Here => {
                        return Err(io::ErrorKind::InvalidData.into());
                    }
                }
            }
        }
    }

    /// Passes on what is still said once the reply is made: its sound.
    pub async fn rest(mut self, stop: &Stop, hears: &mut impl Hears) -> io::Result<()> {
        let (mut is_stopped, mut pings) = (false, pings());
        loop {
            tokio::select! {
                biased;
                _ = pings.tick() => self.write(&Tells::Here).await?,
                () = stop.wait(), if !is_stopped => {
                    is_stopped = true;
                    self.write(&Tells::Stop(Told::default())).await?;
                }
                said = self.hear() => match said? {
                    Said::Event(event) => hears.event(&event.kind, event.values),
                    Said::End => return Ok(()),
                    _ => return Err(io::ErrorKind::InvalidData.into()),
                }
            }
        }
    }

    /// The answer to what is asked for in one line, which is told of `stop` once that comes.
    pub async fn answer(mut self, stop: impl Future<Output = Told>) -> io::Result<Value> {
        tokio::pin!(stop);
        let (mut is_stopped, mut pings) = (false, pings());
        loop {
            tokio::select! {
                biased;
                _ = pings.tick() => self.write(&Tells::Here).await?,
                told = &mut stop, if !is_stopped => {
                    is_stopped = true;
                    self.write(&Tells::Stop(told)).await?;
                }
                said = self.hear() => return match said? {
                    Said::Answer(value) => Ok(value),
                    _ => Err(io::ErrorKind::InvalidData.into()),
                }
            }
        }
    }
}

/// What the engine has for the worker, if one is under way.
async fn next(engaged: &mut Option<Engaged<'_>>) -> Option<Value> {
    match engaged {
        Some(engaged) => engaged.next().await,
        None => std::future::pending().await,
    }
}

fn begin<'a>(
    engines: &Engines,
    asked: Engine,
    turns: Arc<Calls>,
    inbox: &'a Inbox,
    stop: Stop,
) -> anyhow::Result<Engaged<'a>> {
    let server = block_in_place(|| engines.server(&asked.server))?;
    engines.engage(server, asked.asked, turns, inbox, stop)
}

/// Whether a socket's other end was closed.
fn is_gone(error: &io::Error) -> bool {
    use io::ErrorKind::{BrokenPipe, ConnectionReset};
    matches!(error.kind(), BrokenPipe | ConnectionReset)
}

/// Reads a line. An error has only its kind: the line may hold someone's words.
fn read(line: &[u8]) -> io::Result<Said> {
    parsed(line).map_err(|_| io::ErrorKind::InvalidData.into())
}

fn parsed(line: &[u8]) -> io::Result<Said> {
    #[derive(Deserialize)]
    struct Says<'a> {
        say: &'a str,
    }
    #[derive(Deserialize)]
    struct Answer {
        value: Value,
    }
    // In two steps: a type that is told by a field could not leave the checkpoint as it is written.
    let Says { say } = serde_json::from_slice(line)?;
    Ok(match say {
        "event" => Said::Event(serde_json::from_slice(line)?),
        "want" => Said::Want,
        "gives" => Said::Gives,
        "leaves" => Said::Leaves,
        "checkpoint" => Said::Checkpoint(serde_json::from_slice(line)?),
        "reads" => Said::Reads,
        "ending" => Said::Ending,
        "title" => Said::Title(serde_json::from_slice(line)?),
        "answer" => Said::Answer(serde_json::from_slice::<Answer>(line)?.value),
        "over" => Said::Over(serde_json::from_slice(line)?),
        "engine" => Said::Engine(serde_json::from_slice(line)?),
        "took" => Said::Took,
        "watched" => Said::Watched(serde_json::from_slice::<Watched>(line)?.answer),
        "end" => Said::End,
        "here" => Said::Here,
        _ => return Err(io::ErrorKind::InvalidData.into()),
    })
}

/// Notes what the line and the inbox must know of an event: which tools run, for a stop that waits for
/// them, and how many of the words added the agent has taken.
fn note(event: &Event, ticket: &Ticket, inbox: &Inbox) {
    let number = |name| event.values.get(name).and_then(Value::as_u64);
    match event.kind.as_str() {
        "step" => {
            let kind = event.values.get("kind").and_then(Value::as_str);
            if let (Some(kind @ ("tool" | "tool_done")), Some(id)) = (kind, number("step_id")) {
                ticket.tool(id, kind == "tool");
            }
        }
        "steered" => {
            let count = number("count").and_then(|count| usize::try_from(count).ok());
            inbox.took(count.unwrap_or(0));
        }
        _ => {}
    }
}

/// Nothing asks for the engine with these.
#[cfg(test)]
pub(super) fn unasked() -> Engines {
    let roots = rustls::RootCertStore::empty();
    let wire = jarvis_tools_web::wire::System::new(roots).unwrap();
    let (books, _) = crate::engine::meter::tests::meters(i64::MAX);
    Engines::new(Arc::new(wire), Arc::new(|_| Ok(false)), books)
}

#[cfg(test)]
pub(super) mod tests {
    use std::{sync::Arc, time::Duration};

    use serde_json::json;
    use tokio::time::timeout;

    use super::super::line::{self, Line, Manner};
    use super::*;

    #[derive(Default)]
    struct Heard {
        events: Vec<(String, Map<String, Value>)>,
        checkpoints: Vec<String>,
        titles: Vec<Title>,
    }

    impl Hears for Heard {
        fn event(&mut self, kind: &str, values: Map<String, Value>) {
            self.events.push((kind.to_owned(), values));
        }

        async fn checkpoint(&mut self, state: Box<RawValue>) {
            self.checkpoints.push(state.get().to_owned());
        }

        fn title(&mut self, title: Title) {
            self.titles.push(title);
        }

        fn cut(&mut self) {}
    }

    /// The Python server's end.
    struct Worker(BufReader<OwnedReadHalf>, OwnedWriteHalf);

    impl Worker {
        async fn say(&mut self, said: &Value) {
            let line = said.to_string() + "\n";
            self.1.write_all(line.as_bytes()).await.unwrap();
        }

        async fn hear(&mut self) -> Value {
            let mut line = String::new();
            let read = timeout(Duration::from_secs(10), self.0.read_line(&mut line));
            assert!(read.await.unwrap().unwrap() > 0, "the program ended");
            serde_json::from_str(&line).unwrap()
        }

        /// The next line that says more than that the program is there, and none once that is gone.
        async fn answer(&mut self) -> Option<Value> {
            loop {
                let mut line = String::new();
                let read = timeout(Duration::from_secs(10), self.0.read_line(&mut line));
                if read.await.unwrap().ok()? == 0 {
                    return None;
                }
                let said: Value = serde_json::from_str(&line).unwrap();
                if said["say"] != "here" {
                    return Some(said);
                }
            }
        }
    }

    async fn begin(asked: &Asked<'_>) -> (Work, Worker) {
        let (ours, theirs) = UnixStream::pair().unwrap();
        let (lines, out) = theirs.into_split();
        let work = Work::begin(ours, asked).await.unwrap();
        (work, Worker(BufReader::new(lines), out))
    }

    async fn ticket(line: &Arc<Line>, profile: &str) -> Ticket {
        let asked = line::Asked {
            profile: profile.to_owned(),
            request: profile.to_owned(),
            session: String::new(),
            chat: profile.to_owned(),
        };
        line.admit(asked, true).await.ok().unwrap()
    }

    fn message(meta: &RawValue) -> Message<'_> {
        Message {
            profile: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            meta,
            known: false,
            words: "Read my notes",
            clip: "",
            speak: false,
            opus: false,
            waited_s: 0.5,
            file: None,
            events: None,
            seq: 0,
            goes_on: false,
        }
    }

    /// `tests/test_webchat_turn_worker.py` plays the other side of the same lines.
    #[tokio::test]
    async fn both_sides_hold_to_one_conversation() {
        let engines = unasked();
        #[derive(Deserialize)]
        struct Cases {
            reply: Vec<(String, Value)>,
        }
        let cases = include_str!("../../../../contracts/cases/turn.json");
        let mut said = serde_json::from_str::<Cases>(cases).unwrap().reply;
        let end = said.pop().unwrap().1;
        let asked = said.remove(0).1;
        let meta = serde_json::value::to_raw_value(&asked["meta"]).unwrap();
        let (mut work, mut worker) = begin(&Asked::Reply(message(&meta))).await;
        assert_eq!(worker.hear().await, asked);

        let line = Line::new(1);
        let own = ticket(&line, "own").await;
        own.seat(|_| ()).await.unwrap();
        let (second, third) = (ticket(&line, "second").await, ticket(&line, "third").await);
        let inbox = Inbox::default();
        let mut heard = Heard::default();
        let (told, over) = {
            let plays = async {
                let mut told = Vec::new();
                for (who, line) in &said {
                    if who == "python" {
                        worker.say(line).await;
                        told.push(line.clone());
                        if line["say"] == "gives" && told.len() < 6 {
                            second.seat(|_| ()).await.unwrap(); // it has the model by the next want
                        }
                        continue;
                    }
                    match (line["say"].as_str().unwrap(), line["count"].as_u64()) {
                        ("steer", _) => assert!(inbox.add(Steer {
                            id: line["id"].as_str().unwrap().to_owned(),
                            text: line["text"].as_str().unwrap().to_owned(),
                        })),
                        ("ahead", Some(0)) => {
                            second.done();
                            third.seat(|_| ()).await.unwrap();
                        }
                        ("turn", _) => third.done(),
                        _ => {}
                    }
                    assert_eq!(worker.hear().await, *line);
                }
                told
            };
            tokio::join!(plays, work.run(&own, &inbox, &mut heard, &engines))
        };
        let over = over.unwrap();
        assert_eq!(over.failed, "");
        let spent = Spent {
            prompt: 1200,
            completion: 30,
            cached: 1000,
        };
        assert_eq!(over.cost, Cost { spent, written: 0 });
        let of = |what: &str| -> Vec<&Value> {
            told.iter().filter(|line| line["say"] == what).collect()
        };
        let events = heard.events.iter();
        let events: Vec<Value> = events
            .map(|(kind, values)| json!({"say": "event", "kind": kind, "values": values}))
            .collect();
        assert_eq!(events.iter().collect::<Vec<_>>(), of("event"));
        let checkpoint = of("checkpoint")[0]["state"].to_string();
        assert_eq!(heard.checkpoints, [checkpoint]);
        assert_eq!(heard.titles[0].reply, "I read it. Shortly.");
        assert_eq!(inbox.waiting(), []);
        worker
            .say(&json!({"say": "event", "kind": "audio", "values": {"seq": 0}}))
            .await;
        worker.say(&end).await;
        work.rest(&own.stop, &mut heard).await.unwrap();
        assert_eq!(heard.events.last().unwrap().0, "audio");
    }

    #[tokio::test]
    async fn a_stop_waits_for_the_tools_and_is_told_once() {
        let engines = unasked();
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        let (mut work, mut worker) = begin(&Asked::Command(message(&meta))).await;
        worker.hear().await;
        let line = Line::new(1);
        let own = ticket(&line, "own").await;
        own.seat(|_| ()).await.unwrap();
        let (inbox, mut heard) = (Inbox::default(), Heard::default());
        let step =
            |kind| json!({"say": "event", "kind": "step", "values": {"kind": kind, "step_id": 7}});
        let plays = async {
            worker.say(&step("tool")).await;
            worker
                .say(&json!({"say": "checkpoint", "at": 1, "state": {}}))
                .await;
            assert_eq!(worker.hear().await, json!({"say": "kept", "at": 1}));
            let gently = Manner {
                settles: true,
                replaces: true,
            };
            assert!(line.stop("own", "own", "", gently));
            worker
                .say(&json!({"say": "checkpoint", "at": 2, "state": {}}))
                .await;
            assert_eq!(worker.hear().await["say"], "kept", "the tool still runs");
            worker.say(&step("tool_done")).await;
            let told = worker.hear().await;
            let stop = json!({"say": "stop", "asked": true, "replaced": true, "signed_out": false, "cut": false});
            assert_eq!(told, stop);
            worker
                .say(&json!({"say": "over", "timings": null, "failed": ""}))
                .await;
        };
        let ((), over) = tokio::join!(plays, work.run(&own, &inbox, &mut heard, &engines));
        assert_eq!(over.unwrap().timings, None);
    }

    #[tokio::test]
    async fn words_added_as_the_reply_ends_wait_for_the_next_request() {
        let engines = unasked();
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        let steer = |id: &str| Steer {
            id: id.to_owned(),
            text: "Shortly".to_owned(),
        };
        let (line, done) = (
            Line::new(1),
            json!({"say": "event", "kind": "done", "values": {}}),
        );
        let over = json!({"say": "over", "timings": null, "failed": ""});
        for is_sent in [true, false] {
            let own = ticket(&line, "own").await;
            let (inbox, mut heard) = (Inbox::default(), Heard::default());
            let (mut work, mut worker) = begin(&Asked::Reply(message(&meta))).await;
            worker.hear().await;
            let plays = async {
                worker.say(&json!({"say": "reads"})).await;
                if is_sent {
                    assert!(inbox.add(steer("sent")));
                    assert_eq!(worker.hear().await["id"], "sent");
                    worker.say(&done).await; // it crossed the end of the reply
                } else {
                    worker.say(&done).await;
                    worker.say(&over).await;
                    assert!(inbox.add(steer("late"))); // before this program reads that
                }
                worker.say(&over).await;
            };
            let ((), ended) = tokio::join!(plays, work.run(&own, &inbox, &mut heard, &engines));
            assert!(ended.is_ok());
            assert_eq!(inbox.waiting().len(), 1, "neither lost nor taken");
            inbox.close();
            assert!(!inbox.add(steer("later")), "it goes into the chat's queue");
        }
    }

    #[tokio::test]
    async fn a_worker_that_is_gone_ends_the_work() {
        let engines = unasked();
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        let line = Line::new(1);
        let own = ticket(&line, "own").await;
        let (inbox, mut heard) = (Inbox::default(), Heard::default());
        let (mut work, mut worker) = begin(&Asked::Reply(message(&meta))).await;
        worker
            .1
            .write_all(b"{\"say\": \"ending\"}\n{\"say\": \"ov")
            .await
            .unwrap();
        drop(worker);
        let gone = work
            .run(&own, &inbox, &mut heard, &engines)
            .await
            .unwrap_err();
        assert!(matches!(
            gone.kind(),
            io::ErrorKind::UnexpectedEof | io::ErrorKind::ConnectionReset
        ));
    }

    #[tokio::test]
    async fn an_end_counts_that_the_worker_told_before_it_took_all() {
        let engines = unasked();
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        let line = Line::new(1);
        let own = ticket(&line, "own").await;
        let (inbox, mut heard) = (Inbox::default(), Heard::default());
        let (mut work, mut worker) = begin(&Asked::Reply(message(&meta))).await;
        worker
            .say(&json!({"say": "event", "kind": "done", "values": {}}))
            .await;
        worker
            .say(&json!({"say": "over", "timings": null, "failed": ""}))
            .await;
        worker.say(&json!({"say": "end"})).await;
        drop(worker);
        assert!(line.stop("own", "own", "", Manner::default()));
        let over = work.run(&own, &inbox, &mut heard, &engines).await;
        assert_eq!(over.unwrap().failed, "");
        assert_eq!(heard.events[0].0, "done");
        work.rest(&own.stop, &mut heard).await.unwrap();
    }

    #[tokio::test]
    async fn neither_side_is_held_up_when_both_say_much_at_once() {
        let engines = unasked();
        const TIMES: usize = 300;
        let long = "x".repeat(60_000);
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        let (mut work, Worker(mut lines, mut out)) = begin(&Asked::Reply(message(&meta))).await;
        let line = Line::new(1);
        let own = ticket(&line, "own").await;
        let (inbox, mut heard) = (Inbox::default(), Heard::default());
        let says = async {
            let state = json!({"say": "checkpoint", "at": 1, "state": {"words": long}}).to_string();
            out.write_all(b"{\"say\": \"reads\"}\n").await.unwrap();
            for _ in 0..TIMES {
                out.write_all((state.clone() + "\n").as_bytes())
                    .await
                    .unwrap();
                inbox.add(Steer {
                    id: String::new(),
                    text: long.clone(),
                });
            }
            out.write_all(b"{\"say\": \"over\", \"timings\": null, \"failed\": \"\"}\n")
                .await
                .unwrap();
        };
        let hears = async {
            let (mut kept, mut steers, mut said) = (0, 0, String::new());
            lines.read_line(&mut said).await.unwrap();
            while kept < TIMES {
                said.clear();
                lines.read_line(&mut said).await.unwrap();
                kept += usize::from(said.contains("kept"));
                steers += usize::from(said.contains("steer"));
            }
            steers
        };
        let all = async { tokio::join!(says, hears, work.run(&own, &inbox, &mut heard, &engines)) };
        let ((), steers, over) = timeout(Duration::from_secs(20), all).await.unwrap();
        assert!(over.is_ok());
        assert_eq!(
            (heard.checkpoints.len(), steers),
            (TIMES, inbox.waiting().len())
        );
    }

    /// What each way of waiting for a worker comes to, whose other end does nothing by itself.
    async fn waits(how: &str, mut work: Work) -> io::Result<()> {
        let engines = unasked();
        let line = Line::new(1);
        let own = ticket(&line, "own").await;
        let (inbox, mut heard) = (Inbox::default(), Heard::default());
        match how {
            "run" => work.run(&own, &inbox, &mut heard, &engines).await.map(drop),
            "rest" => work.rest(&own.stop, &mut heard).await,
            _ => work.answer(std::future::pending()).await.map(drop),
        }
    }

    #[tokio::test(start_paused = true)]
    async fn a_worker_that_hangs_is_left_after_a_while() {
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        for how in ["run", "rest", "answer"] {
            let (work, mut worker) = begin(&Asked::Reply(message(&meta))).await;
            worker.1.write_all(b"{\"say\": ").await.unwrap(); // it stops in the middle of a line
            let began = Instant::now();
            let ended = timeout(SILENT * 2, waits(how, work)).await;
            let error = ended.expect("nobody waits without an end").unwrap_err();
            assert_eq!(error.kind(), io::ErrorKind::TimedOut, "{how}");
            assert!(began.elapsed() >= SILENT);
        }
    }

    #[tokio::test(start_paused = true)]
    async fn quiet_work_goes_on_while_each_side_shows_that_it_is_there() {
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        for (how, end) in [
            ("run", json!({"say": "over", "timings": null, "failed": ""})),
            ("rest", json!({"say": "end"})),
            ("answer", json!({"say": "answer", "value": 1})),
        ] {
            let (work, mut worker) = begin(&Asked::Reply(message(&meta))).await;
            worker.hear().await;
            let plays = async {
                let began = Instant::now();
                while began.elapsed() < SILENT * 3 {
                    assert_eq!(worker.hear().await, json!({"say": "here"}));
                    worker.say(&json!({"say": "here"})).await;
                }
                worker.say(&end).await;
            };
            let ((), ended) = tokio::join!(plays, waits(how, work));
            assert!(ended.is_ok(), "{how}");
        }
    }

    /// What the worker asks of the engine for the request `own`. `script` stands for the engine.
    pub fn engine_line(folder: &Path, account: &str, request: &str, script: Option<&str>) -> Value {
        let at = |name: &str| folder.join(name);
        let command = ["/bin/sh", "-c", script.unwrap_or_default()];
        let server = json!({
            "is_usable": script.is_some(),
            "engine": {"command": [command, true]},
            "tools": {"command": command},
            "modules": folder,
            "model": {
                "address": "http://127.0.0.1:9/v1", "key": "", "patience_s": 1.0, "connect_s": 1.0,
                "is_remote": false, "certificates": "",
            },
            "served": {
                "name": "m", "temperature": null, "thinking_temperature": null, "logit_bias": {},
                "efforts": {}, "patience_s": 1.0,
            },
            "shown": {"private": [], "receipt_label": "Done", "receipt": "^$"},
            "chat": {}, "coding": {}, "shell_s": 1, "setup": {}, "log_level": "INFO",
            "filters": at("filters"),
            "folders": [at("home"), at("home/config"), at("home/state"), at("home/data")],
        });
        let asked = json!({
            "profile": at("profiles").join(account), "workspace": at("workspaces").join(account),
            "request": request, "logged": "", "account": "", "session": "20261222-101500-aaaaaa",
            "words": "When is high water?", "history": [], "summary": null, "pictures": [],
            "effort": "", "sees": false, "window": null, "resume": null, "goes_on": false,
            "web_state": "", "sites": [], "is_owner": false, "watches": false, "todos": null,
        });
        json!({"say": "engine", "asked": asked, "server": server})
    }

    /// How a request of the account `own` ends whose worker does what `plays` says.
    async fn ends<F: Future<Output = Worker>>(plays: impl FnOnce(Worker) -> F) -> io::ErrorKind {
        let engines = unasked();
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        let own = ticket(&Line::new(1), "own").await;
        let (inbox, mut heard) = (Inbox::default(), Heard::default());
        let (mut work, mut worker) = begin(&Asked::Reply(message(&meta))).await;
        worker.hear().await;
        let plays = async { drop(plays(worker).await) };
        let works = async {
            let over = work.run(&own, &inbox, &mut heard, &engines).await;
            drop(work); // its end is what the worker hears of it
            over
        };
        let ((), over) = tokio::join!(plays, works);
        over.err().unwrap().kind()
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn a_worker_has_the_engine_do_its_own_request_and_that_once() {
        let folder = Path::new("/nonexistent");
        let ended = |line: Value| async move {
            let kind = ends(|mut worker| async move {
                worker.say(&line).await;
                worker.answer().await;
                worker
            });
            kind.await
        };
        let own = engine_line(folder, "own", "own", None);
        assert_eq!(ended(own.clone()).await, io::ErrorKind::UnexpectedEof);
        let mut mixed = own.clone();
        mixed["asked"]["workspace"] = json!(folder.join("workspaces/other"));
        for line in [
            engine_line(folder, "other", "own", None),
            engine_line(folder, "own", "other", None),
            mixed,
        ] {
            assert_eq!(ended(line).await, io::ErrorKind::InvalidData);
        }
        let twice = ends(|mut worker| async move {
            worker.say(&own).await;
            assert_eq!(worker.answer().await.unwrap()["end"], "model");
            worker.say(&own).await;
            worker.answer().await;
            worker
        });
        assert_eq!(twice.await, io::ErrorKind::InvalidData);
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn an_engine_goes_on_only_once_its_checkpoint_was_kept() {
        for is_kept in [true, false] {
            let folder = super::super::files::Scratch::new();
            for name in ["profiles/own/state/jarvis", "workspaces/own"] {
                std::fs::create_dir_all(folder.0.join(name)).unwrap();
            }
            let line = engine_line(&folder.0, "own", "own", Some("cat > /dev/null"));
            let kind = ends(|mut worker| async move {
                worker.say(&line).await;
                let told = worker.answer().await.unwrap();
                assert_eq!(told["kind"], "checkpoint", "{told}");
                if is_kept {
                    let state = json!({"say": "checkpoint", "at": 1, "state": told["value"]});
                    worker.say(&state).await;
                    assert_eq!(worker.answer().await.unwrap()["say"], "kept");
                }
                worker.say(&json!({"say": "took"})).await;
                worker
            });
            let how = [io::ErrorKind::InvalidData, io::ErrorKind::UnexpectedEof];
            assert_eq!(kind.await, how[usize::from(is_kept)]);
        }
    }

    #[tokio::test]
    async fn a_line_without_an_end_is_not_kept_for_ever() {
        let meta = RawValue::from_string("{}".to_owned()).unwrap();
        for (longest, kind) in [
            (99, io::ErrorKind::InvalidData),
            (100, io::ErrorKind::UnexpectedEof),
        ] {
            let (mut work, mut worker) = begin(&Asked::Reply(message(&meta))).await;
            worker.hear().await;
            work.longest = longest;
            worker.1.write_all(&[b' '; 100]).await.unwrap();
            drop(worker);
            assert_eq!(waits("rest", work).await.unwrap_err().kind(), kind);
        }
    }

    #[test]
    fn an_error_holds_none_of_the_words_of_its_line() {
        for line in [
            json!({"say": "event", "kind": "text", "values": "A secret"}),
            json!({"say": "over", "timings": "A secret", "failed": ""}),
            json!({"say": "A secret"}),
            json!("A secret"),
        ] {
            let error = read(line.to_string().as_bytes()).err().unwrap();
            assert_eq!(error.kind(), io::ErrorKind::InvalidData);
            assert!(!format!("{error} {error:?}").contains("secret"));
        }
    }

    #[tokio::test]
    async fn what_is_asked_for_in_one_line_is_answered_in_one() {
        let title = Title {
            chat: "c".to_owned(),
            until: 5,
            words: "Words".to_owned(),
            reply: "Reply".to_owned(),
        };
        let asked = Asked::Title {
            profile: "a",
            request: "e",
            title: &title,
            infers: true,
        };
        let (work, mut worker) = begin(&asked).await;
        let heard = json!({"do": "title", "profile": "a", "request": "e", "chat": "c", "until": 5, "words": "Words", "reply": "Reply", "infers": true});
        assert_eq!(worker.hear().await, heard);
        let plays = async {
            assert_eq!(worker.hear().await["say"], "stop");
            worker.say(&json!({"say": "answer", "value": false})).await;
        };
        let ((), answer) = tokio::join!(plays, work.answer(async { Told::default() }));
        assert_eq!(answer.unwrap(), json!(false));
    }

    #[tokio::test]
    async fn the_worker_gets_all_that_it_reads() {
        let meta = RawValue::from_string("{\"chat\": \"c\"}".to_owned()).unwrap();
        let keep = Asked::Keep {
            message: message(&meta),
            replaced: true,
        };
        let (_work, mut worker) = begin(&keep).await;
        let heard = worker.hear().await;
        assert_eq!(
            (&heard["do"], &heard["replaced"]),
            (&json!("keep"), &json!(true))
        );
        assert_eq!(heard["meta"], json!({"chat": "c"}));
        let compact = Asked::Compact {
            profile: "a",
            request: "r",
            chat: "c",
            focus: "dates",
        };
        let (_work, mut worker) = begin(&compact).await;
        let heard =
            json!({"do": "compact", "profile": "a", "request": "r", "chat": "c", "focus": "dates"});
        assert_eq!(worker.hear().await, heard);
        let recover = Asked::Recover {
            profile: "a",
            file: Path::new("/runs/a/c.e.json"),
        };
        let (_work, mut worker) = begin(&recover).await;
        let heard = json!({"do": "recover", "profile": "a", "file": "/runs/a/c.e.json"});
        assert_eq!(worker.hear().await, heard);
    }
}
