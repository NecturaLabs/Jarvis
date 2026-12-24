//! Works out requests for `tools/rust_agent.py`, where a test has its own tools, model and hooks.
//!
//! Both ends of the socket, which is standard input, say one JSON object per line. The first one says
//! what the agent has: `{"modes": {name: {"tools", "prompt", "limits", "sees"}}, "front", "settings", "state",
//! "shared", "sandbox"}`. Then the test has it do something:
//! `{"id", "do": "answer" | "ahead" | "glance" | "load" | "save" | "forget" | "stop", …}`, and hears `{"id", "done"}`. What this program needs
//! from the test it asks with `{"ask", "what", …}`, and is told `{"to", "said"}`. An answer of the model
//! may come in pieces, `{"to", "piece"}`, before it is said whole.

use std::{
    collections::HashMap,
    error::Error,
    io::{BufRead as _, BufReader, Write as _},
    os::{
        fd::{AsFd as _, OwnedFd},
        unix::net::UnixStream,
    },
    path::Path,
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicU64, Ordering},
        mpsc::{Receiver, Sender, channel},
    },
    thread,
    time::{Duration, Instant},
};

use jarvis_agent::{
    ahead::What,
    call::Whose,
    groups,
    limits::{Limits, Thinking},
    model::{Model, Patience, Piece},
    request::{Beside, Jarvis, Mark, Modes, Wish},
    run::{Hears, Over, Progress},
    setup::Setup,
    talk::Talk,
    tool::{Asked, Desk, Done, Facts, Failed, Group, How},
};
use jarvis_gate::Args;
use jarvis_model::fault::{Fault, Kind};
use jarvis_operations::{Front, Operation, Voice};
use jarvis_services::{Mode, Place};
use jarvis_settings::folders::Folders;
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use jarvis_tools_web::wire::{System, authorities};
use serde_json::{Map, Value, json};

type Fallible<T> = Result<T, Box<dyn Error>>;

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

fn words<'v>(of: &'v Value, name: &str) -> &'v str {
    of[name].as_str().unwrap_or_default()
}

/// The way to the test.
struct Link {
    write: Mutex<UnixStream>,
    asked: AtomicU64,
    waits: Mutex<HashMap<u64, Sender<Value>>>,
}

impl Link {
    fn tell(&self, line: &Value) {
        let line = format!("{line}\n");
        // A test that is over hears nothing more.
        let _ = lock(&self.write).write_all(line.as_bytes());
    }

    fn asks(&self, what: &str, mut about: Value) -> (u64, Receiver<Value>) {
        let name = self.asked.fetch_add(1, Ordering::Relaxed);
        let (tells, told) = channel();
        lock(&self.waits).insert(name, tells);
        about["ask"] = name.into();
        about["what"] = what.into();
        self.tell(&about);
        (name, told)
    }

    fn ask(&self, what: &str, about: Value) -> Value {
        let (name, told) = self.asks(what, about);
        let said = told.recv().unwrap_or_default();
        lock(&self.waits).remove(&name);
        said["said"].clone()
    }

    fn told(&self, line: Value) {
        let waits = lock(&self.waits);
        if let Some(waits) = line["to"].as_u64().and_then(|name| waits.get(&name)) {
            let _ = waits.send(line);
        }
    }

    /// Nobody answers any more.
    fn is_over(&self) {
        lock(&self.waits).clear();
    }
}

/// The tools of the test.
struct Given(Arc<Link>, Vec<String>);

impl Given {
    fn about(asked: &Asked<'_>) -> Value {
        let (moment, request) = (asked.moment, &asked.moment.request);
        json!({
            "tool": asked.tool.name,
            "args": asked.args,
            "request": {
                "foreign": request.foreign,
                "delegated": request.delegated,
                "scheduled": request.scheduled,
                "overlap": request.overlap,
                "noted": request.noted,
                "private": request.private,
                "words": request.words,
                "outside": request.outside,
            },
            "contained": moment.is_contained,
            "heard": *moment.heard,
            "left": moment.until.saturating_duration_since(Instant::now()).as_secs_f64(),
        })
    }

    fn failed(said: &Value) -> Option<Failed> {
        let failed = &said["failed"];
        let how = match failed["how"].as_str()? {
            "refused" => How::Refused,
            "nudged" => How::Nudged,
            "stopped" => How::Stopped,
            "uncertain" => How::Uncertain,
            "broken" => How::Broken,
            _ => How::Failed,
        };
        let origin = failed["origin"].as_str().unwrap_or("tool_status");
        Some(Failed::new(how, words(failed, "why")).said_by(origin, words(failed, "note")))
    }

    fn names(said: &Value) -> Vec<String> {
        let names = said.as_array().into_iter().flatten();
        names.filter_map(Value::as_str).map(Into::into).collect()
    }
}

impl Group for Given {
    fn has(&self, tool: &str) -> bool {
        self.1.iter().any(|one| one == tool)
    }

    fn is_offered(&self, tool: &str) -> bool {
        self.0.ask("offered", json!({"tool": tool})) == true
    }

    fn facts(&self, asked: &Asked<'_>) -> Result<Facts, Failed> {
        let said = self.0.ask("facts", Self::about(asked));
        if let Some(failed) = Self::failed(&said) {
            return Err(failed);
        }
        Ok(Facts {
            serious: words(&said, "serious").into(),
            is_unsteered: said["unsteered"] == true,
            withheld: Self::names(&said["withheld"]),
        })
    }

    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        let said = self.0.ask("prepare", Self::about(asked));
        if let Some(failed) = Self::failed(&said) {
            return Err(failed);
        }
        Ok(serde_json::from_value(said["args"].clone()).unwrap_or_default())
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let said = self.0.ask("run", Self::about(asked));
        if let Some(failed) = Self::failed(&said) {
            return Err(failed);
        }
        let is = |name: &str| said[name] == true;
        let text = |name: &str| words(&said, name).to_owned();
        let looks = said["looks"].as_array().into_iter().flatten();
        let picture = text("picture");
        Ok(Done {
            text: text("text"),
            origin: text("origin"),
            is_ok: is("ok"),
            spoken: text("spoken"),
            written: text("written"),
            note: text("note"),
            picture: (!picture.is_empty()).then(|| (picture, text("caption"))),
            looks: looks
                .map(|look| (words(look, "name").into(), words(look, "url").into()))
                .collect(),
            has_acted: is("acted"),
            is_uncertain: is("uncertain"),
            has_sounded: is("sounded"),
            is_quiet: is("quiet"),
            forgets: is("forgets"),
            is_truncated: is("truncated"),
            effort: text("effort"),
            mode: text("mode"),
            category: text("category"),
            entries: serde_json::from_value(said["entries"].clone()).unwrap_or_default(),
            prose: text("prose"),
            waited: Duration::ZERO,
            observed: None,
        })
    }

    fn summary(&self, asked: &Asked<'_>) -> String {
        let said = self.0.ask("summary", Self::about(asked));
        said.as_str().unwrap_or_default().into()
    }

    fn start_of(&self, _: &Desk, tool: &str, cut: &str) -> Option<Args> {
        let said = self.0.ask("start_of", json!({"tool": tool, "cut": cut}));
        serde_json::from_value(said).ok()
    }

    fn delivered(&self, asked: &Asked<'_>, read: &str) -> bool {
        let mut about = Self::about(asked);
        about["read"] = read.into();
        self.0.ask("delivered", about) == true
    }

    fn kept(&self, text: &str) -> String {
        let said = self.0.ask("kept", json!({"text": text}));
        said.as_str().unwrap_or(text).into()
    }

    fn heard(&self, words: &str) {
        self.0.ask("heard", json!({"text": words}));
    }

    fn gave(&self, text: &str) {
        self.0.ask("gave", json!({"text": text}));
    }

    fn left(&self, _: &Desk) {
        self.0.ask("left", json!({}));
    }

    fn over(&self, _: &Desk) {
        self.0.ask("over", json!({}));
    }

    fn withheld(&self, tool: &str, args: &Args) -> Vec<String> {
        let said = self.0.ask("withheld", json!({"tool": tool, "args": args}));
        Self::names(&said)
    }

    fn stays(&self, tool: &str, args: &Args) -> bool {
        self.0.ask("stays", json!({"tool": tool, "args": args})) == true
    }

    fn looks_for(&self, tool: &str, args: &Args) -> Option<String> {
        let said = self.0.ask("looks_for", json!({"tool": tool, "args": args}));
        said.as_str().filter(|it| !it.is_empty()).map(Into::into)
    }
}

/// The model of the test.
struct Scripted(Arc<Link>);

impl Model for Scripted {
    fn is_loaded(&self) -> Option<bool> {
        self.0.ask("loaded", json!({})).as_bool()
    }

    fn ask(
        &self,
        body: &Value,
        patience: Patience,
        stop: &Stop,
        mut hear: Option<&mut (dyn FnMut(Piece<'_>) + Send)>,
    ) -> Result<Value, Fault> {
        let fault = |kind, text: &str| {
            Err(Fault {
                kind,
                is_remote: false,
                text: text.into(),
            })
        };
        let about = json!({
            "body": body,
            "streams": hear.is_some(),
            "answer_s": patience.answer.as_secs_f64(),
            "load_s": patience.load.as_secs_f64(),
        });
        let (_, told) = self.0.asks("model", about);
        while let Ok(line) = told.recv() {
            let piece = &line["piece"];
            if let (Some(hear), true) = (&mut hear, piece.is_object()) {
                if let Some(count) = piece["thought"].as_u64() {
                    hear(Piece::Thought(usize::try_from(count).unwrap_or_default()));
                } else if let Some(at) = piece["at"].as_u64() {
                    hear(Piece::Call {
                        at: usize::try_from(at).unwrap_or_default(),
                        name: words(piece, "name"),
                        arguments: words(piece, "arguments"),
                    });
                } else {
                    hear(Piece::Words(words(piece, "words")));
                }
                // The test goes on once this piece was dealt with, and says whether that ended it.
                self.0.ask("taken", json!({}));
                continue;
            }
            let said = &line["said"];
            let text = words(said, "text");
            let fault = |kind, text| {
                fault(kind, text).map_err(|fault| Fault {
                    is_remote: said["remote"] == true,
                    ..fault
                })
            };
            return match said["fault"].as_str() {
                None => Ok(said.clone()),
                Some("stopped") => fault(Kind::Stopped, text),
                Some("too_long") => fault(Kind::TooLong(said["tokens"].as_u64()), text),
                Some("missing") => fault(Kind::Missing, text),
                Some("no_room") => fault(Kind::NoRoom, text),
                Some("off") => fault(Kind::Off, text),
                Some("gone") => fault(Kind::Gone, text),
                Some("refused") => fault(Kind::Refused, text),
                Some(_) => fault(Kind::Lost, text),
            };
        }
        stop.set();
        fault(Kind::Stopped, "the test is over")
    }
}

/// The hooks of the test. Those that it lacks are named, and are not there for Jarvis either.
struct Told<'a> {
    link: &'a Link,
    has: &'a Value,
}

impl Told<'_> {
    fn tell(&self, hook: &str, about: Value) -> Value {
        self.link.ask("hook", json!({"hook": hook, "about": about}))
    }
}

impl Hears for Told<'_> {
    fn waking(&self) {
        self.tell("waking", json!([]));
    }

    fn still_waiting(&self) {
        self.tell("still_waiting", json!([]));
    }

    fn shows(&self) -> bool {
        self.has["shows"] == true
    }

    fn drafts(&self) -> bool {
        self.has["drafts"] == true
    }

    fn progress(&self, now: &Progress) {
        if self.has["progress"] == true {
            let about = json!([now.doing, now.tokens, now.seconds, now.step, now.last]);
            self.tell("progress", about);
        }
    }

    fn draft(&self, reply: &str) {
        self.tell("draft", json!([reply]));
    }

    fn says(&self, line: &str) {
        self.tell("says", json!([line]));
    }

    fn say(&self, sentence: &str) {
        self.tell("speak", json!([sentence]));
    }

    fn hush(&self) {
        self.tell("hush", json!([]));
    }

    fn quiet(&self) {
        self.tell("quiet", json!([]));
    }

    fn answering(&self) {
        self.tell("answering", json!([]));
    }

    fn narrate(&self, line: &str) -> bool {
        self.tell("narrate", json!([line])) == true
    }

    fn slow(&self, tool: &str) {
        self.tell("started_slow", json!([tool]));
    }

    fn before_a_step(&self) {
        self.tell("before_a_step", json!([]));
    }

    fn session(&self, name: &str) {
        self.tell("session", json!([name]));
    }

    fn heard(&self) -> Option<String> {
        self.tell("heard_reply", json!([])).as_str().map(Into::into)
    }

    fn is_spoken_over(&self) -> bool {
        self.has["steers"] == true && self.tell("steering", json!([])) == true
    }

    fn words(&self) -> Vec<Over> {
        let said = self.tell("steer", json!([]));
        serde_json::from_value(said).unwrap_or_default()
    }

    fn until_heard(&self) -> bool {
        self.tell("until_heard", json!([])) == true
    }

    fn condensed(&self, line: &str) {
        self.tell("condensed", json!([line]));
    }

    fn records(&self) -> bool {
        self.has["records"] == true
    }

    fn recorded(&self, event: &Value) {
        self.tell("recorded", json!([event]));
    }
}

/// The modes of the test.
struct Switches(Arc<Link>);

impl Switches {
    fn ask(&self, what: &str, to: &str, tell: &dyn Fn(&str)) -> Value {
        let said = self.0.ask("mode", json!({"does": what, "to": to}));
        for line in said["says"].as_array().into_iter().flatten() {
            tell(line.as_str().unwrap_or_default());
        }
        said["said"].clone()
    }
}

impl Modes for Switches {
    fn current(&self) -> Mode {
        mode(&self.ask("current", "", &|_| {}))
    }

    fn rest(&self, tell: &dyn Fn(&str), _: &Mark<'_>) {
        self.ask("rest", "", tell);
    }

    fn switch(&self, to: Mode, tell: &dyn Fn(&str), _: &Mark<'_>) -> Result<(), String> {
        let to = if to == Mode::Coding {
            "coding"
        } else {
            "normal"
        };
        match self.ask("switch", to, tell).as_str() {
            None | Some("") => Ok(()),
            Some(why) => Err(why.into()),
        }
    }

    fn used(&self) {
        self.ask("used", "", &|_| {});
    }
}

fn mode(of: &Value) -> Mode {
    if of == "coding" {
        Mode::Coding
    } else {
        Mode::Normal
    }
}

fn thinking(of: &Value) -> Option<Thinking> {
    let effort = ["none", "low", "medium", "high"];
    let effort = effort.into_iter().find(|name| of["effort"] == *name)?;
    let tokens = of["tokens"].as_u64()?;
    Some(Thinking { effort, tokens })
}

fn limits(of: &Value) -> Limits {
    let count = |name: &str| of[name].as_u64().unwrap_or_default();
    let seconds = |name: &str| of[name].as_f64().unwrap_or_default();
    Limits {
        max_steps: count("max_steps"),
        max_tool_calls: count("max_tool_calls"),
        max_seconds: seconds("max_seconds"),
        reply_tokens: count("reply_tokens"),
        tool_text_chars: usize::try_from(count("tool_text_chars")).unwrap_or(usize::MAX),
        memory_tokens: of["memory_tokens"].as_u64(),
        memory_idle_s: seconds("memory_idle_s"),
        context_tokens: count("context_tokens"),
        keeps_work: of["keeps_work"] == true,
        thinking: thinking(&of["thinking"]),
        raised: of["raised"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(thinking)
            .collect(),
        is_routed: of["is_routed"] == true,
        max_lookups: count("max_lookups"),
        thorough_lookups: count("thorough_lookups"),
        thorough_seconds: seconds("thorough_seconds"),
        recall: jarvis_tools_memory::recall_limit(),
    }
}

fn tools(of: &Value) -> Fallible<Vec<Operation>> {
    let tools = of.as_array().into_iter().flatten();
    let tool = |said: &Value| -> Fallible<Operation> {
        let mut fields = said.clone();
        let name = fields["name"].take();
        fields.as_object_mut().ok_or("no tool")?.remove("name");
        let mut tool: Operation = serde_json::from_value(fields)?;
        tool.name = name.as_str().ok_or("a tool without a name")?.into();
        Ok(tool)
    };
    tools.map(tool).collect()
}

fn wish(of: &Value) -> Wish {
    let beside = &of["beside"];
    Wish {
        words: words(of, "words").into(),
        name: words(of, "name").into(),
        recording: words(of, "recording").into(),
        echo: words(of, "echo").into(),
        beside: beside.is_object().then(|| Beside {
            overlap: beside["overlap"] == true,
            wake_gap_s: beside["wake_gap_s"].as_f64(),
        }),
        commands: serde_json::from_value(of["commands"].clone()).unwrap_or_default(),
        whose: Whose {
            is_foreign: of["origin"] == "pc_audio",
            is_delegated: of["delegated"] == true,
            is_scheduled: of["scheduled"] == true,
            steered_by: Given::names(&of["steered_by"]).into_iter().collect(),
        },
    }
}

fn main() -> Fallible<()> {
    if let Some(code) = jarvis_toolbox::helped() {
        std::process::exit(i32::from(code != std::process::ExitCode::SUCCESS));
    }
    let socket = UnixStream::from(std::io::stdin().as_fd().try_clone_to_owned()?);
    let link = Arc::new(Link {
        write: Mutex::new(socket.try_clone()?),
        asked: AtomicU64::default(),
        waits: Mutex::default(),
    });
    let gone: Arc<OwnedFd> = Arc::new(socket.try_clone()?.into());
    let mut lines = BufReader::new(socket).lines();
    let first: Value = serde_json::from_str(&lines.next().ok_or("nothing was said")??)?;

    let folders = Folders::of_user().ok_or("no home")?;
    let mut place = Place::new(
        &folders,
        first["sandbox"] == true,
        Path::new("/usr/bin/python3"),
    )
    .ok_or("no place")?;
    if let Some(state) = first["state"].as_str() {
        place.state = state.into();
    }
    let mut settings = place.settings().map_err(|refused| refused.0)?.values;
    for (section, values) in first["settings"].as_object().into_iter().flatten() {
        for (name, value) in values.as_object().into_iter().flatten() {
            settings[section][name] = value.clone();
        }
    }
    let front = match words(&first, "front") {
        "voice" => Front::Voice,
        _ => Front::Ask,
    };
    let voice = Voice::default();
    let (mut setups, mut names) = (Vec::new(), Vec::new());
    for (name, said) in first["modes"].as_object().into_iter().flatten() {
        let made = Setup::of(
            front,
            mode(&json!(name)),
            true,
            &settings,
            &place,
            "1",
            &voice,
        )?;
        let given = tools(&said["tools"])?;
        names.extend(given.iter().map(|tool| tool.name.clone()));
        setups.push(Setup {
            tools: given,
            prompt: words(said, "prompt").into(),
            limits: limits(&said["limits"]),
            sees: said["sees"] == true,
            ..made
        });
    }
    let here = jarvis_toolbox::Place::here("/proc/self/exe", None);
    let wire = System::new(authorities(Path::new(
        "/etc/ssl/certs/ca-certificates.crt",
    ))?)?;
    let jarvis = Jarvis {
        front,
        place: &place,
        settings: &settings,
        version: "1",
        part: String::new(),
        toolbox: Arc::new(Toolbox::new(here, Arc::new(wire))?),
        groups: &|values: &Map<String, Value>, place: &Place, session: &str| {
            // The rule on the numbers of a sum is the calculator's own.
            let own = names.iter().filter(|name| *name != "calculate").cloned();
            let given = Given(link.clone(), own.collect());
            let mut all: Vec<Box<dyn Group>> = vec![Box::new(given)];
            all.extend(groups::all(values, place, session));
            all
        },
        models: &|_: &Setup, _: &str| Ok(Box::new(Scripted(link.clone()))),
        modes: &Switches(link.clone()),
        voice,
        logs: None,
    };
    let shared = first["shared"].as_f64();
    let shared = shared.map(|idle| (Path::new(&place.state), idle));
    let mut talk = Talk::with(setups, shared);

    let (gives, jobs) = channel::<(Value, Stop)>();
    let running: Arc<Mutex<Option<Stop>>> = Arc::default();
    thread::scope(|scope| {
        let (link, running) = (&link, &running);
        scope.spawn(move || {
            for line in lines.map_while(Result::ok) {
                let Ok(line) = serde_json::from_str::<Value>(&line) else {
                    break;
                };
                if line.get("to").is_some() {
                    link.told(line);
                } else if line["do"] == "stop" {
                    if let Some(stop) = &*lock(running) {
                        stop.set();
                    }
                } else {
                    let stop = Stop::asked_by(gone.clone());
                    *lock(running) = Some(stop.clone());
                    if gives.send((line, stop)).is_err() {
                        break;
                    }
                }
            }
            if let Some(stop) = &*lock(running) {
                stop.set();
            }
            link.is_over();
        });
        for (line, stop) in &jobs {
            let done = if line["do"] == "answer" {
                let told = Told {
                    link,
                    has: &line["hooks"],
                };
                if let Some(text) = jarvis.stale() {
                    told.say(&text);
                    json!({"text": text, "outcome": "failed"})
                } else {
                    match jarvis.answer(&mut talk, &wish(&line["wish"]), &told, &stop) {
                        Ok(reply) => json!({"text": reply.text, "outcome": reply.outcome}),
                        Err(why) => json!({"lost": why}),
                    }
                }
            } else if line["do"] == "ahead" {
                let what = match words(&line, "what") {
                    "prompt" => What::Prompt,
                    "conversation" => What::Conversation,
                    _ => What::IfChanged,
                };
                let (link, id) = (link.clone(), line["id"].clone());
                let tells = move |read| link.tell(&json!({"id": id, "done": {"read": read}}));
                jarvis.reads_ahead(&mut talk, what, &stop, Box::new(tells));
                continue;
            } else if line["do"] == "glance" {
                let (link, id) = (link.clone(), line["id"].clone());
                let tells = move |shows: Result<bool, String>| {
                    let done = match shows {
                        Ok(shows) => json!({"shows": shows}),
                        Err(why) => json!({"unknown": why}),
                    };
                    link.tell(&json!({"id": id, "done": done}));
                };
                let (picture, condition) = (words(&line, "picture"), words(&line, "condition"));
                jarvis.glances(&mut talk, picture, condition, &stop, Box::new(tells));
                continue;
            } else if line["do"] == "load" {
                json!({"loaded": talk.load(Path::new(words(&line, "file")))})
            } else if line["do"] == "save" {
                let saved = talk.save(Path::new(words(&line, "file")));
                json!({"saved": saved.is_ok()})
            } else {
                jarvis.forget(&mut talk);
                json!({})
            };
            link.tell(&json!({"id": line["id"], "done": done}));
        }
    });
    Ok(())
}
