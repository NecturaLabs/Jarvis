//! The requests of the voice service (`jarvis_host/voiceagent.py`), which has the microphone, the speaker
//! and nothing of how a request is worked out. Both talk over a private socket, one JSON object per line
//! (`contracts/voice_agent.json`).
//!
//! The service alone says whose words they are, by how it heard them. It may end a request at any time,
//! and before each step it is asked whether to go on: it waits with that answer while words said over the
//! reply are still made out. A line that makes no sense, or a second request at once, ends this program:
//! the service then says that the request got lost and starts another program for the next one.

use std::{
    collections::{BTreeSet, HashMap},
    io::{self, BufRead as _, BufReader, Read as _, Write as _},
    os::{fd::OwnedFd, unix::net::UnixStream},
    path::PathBuf,
    sync::{
        Arc, Mutex, MutexGuard, PoisonError,
        atomic::{AtomicBool, Ordering},
        mpsc::{Receiver, Sender, channel},
    },
    thread,
};

use anyhow::{Context as _, bail, ensure};
use jarvis_logs::Labels;
use jarvis_operations::{Front, Voice};
use jarvis_program::log;
use jarvis_services::Place;
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::{
    ahead::What,
    call::{PC_AUDIO, Whose},
    endings, groups,
    modes::Shared,
    request::{Beside, Jarvis, Reply, Wish},
    run::{Hears, OWNER, Over},
    server::Servers,
    shortcuts::Reach,
    talk::Live,
};

/// The longest line the service may send.
const LONGEST_LINE: u64 = 16 << 20;

/// What the service has, as it says at first.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct About {
    /// The Python it runs in, and the version of the Jarvis that is installed there.
    pub python: PathBuf,
    pub version: String,
    /// It runs in the profile for trying things out. That stays so until it ends, whatever is chosen.
    pub sandbox: bool,
    pub voice: Voice,
}

#[derive(Deserialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum Said {
    Ask {
        /// What the logs of both call it.
        request: String,
        words: String,
        /// Whose words they are.
        origin: String,
        /// The user let those they hear act for them when the words were said.
        #[serde(default)]
        delegated: bool,
        /// A job fell due.
        #[serde(default)]
        scheduled: bool,
        /// Where text from outside came from that may have steered the request.
        #[serde(default)]
        steered_by: BTreeSet<String>,
        #[serde(default)]
        recording: String,
        #[serde(default)]
        echo: String,
        /// Whether PC audio played just before. Null where nobody listens to it.
        #[serde(default)]
        overlap: Option<bool>,
        #[serde(default)]
        wake_gap_s: Option<f64>,
        /// Whether plain words may do without the model.
        #[serde(default)]
        commands: Reach,
        #[serde(default)]
        live: Live,
    },
    Stop {
        request: String,
    },
    /// To read ahead what the next request begins with.
    Ahead {
        request: String,
        what: What,
        #[serde(default)]
        live: Live,
    },
    /// To look at a picture that a watch took.
    Glance {
        request: String,
        picture: String,
        condition: String,
        #[serde(default)]
        live: Live,
    },
    /// Words were said over the request. They wait until it asks for them.
    SpokenOver {
        request: String,
    },
    /// Of a `question`, by its number.
    Answer {
        question: u64,
        said: Value,
    },
}

struct Job {
    asks: Asks,
    now: Now,
    live: Live,
}

/// What the service says of a request while it runs.
#[derive(Clone)]
struct Now {
    stop: Stop,
    /// Words that were said over it wait.
    is_over: Arc<AtomicBool>,
}

impl Now {
    fn of(service: &Arc<OwnedFd>) -> Self {
        Self {
            stop: Stop::asked_by(service.clone()),
            is_over: Arc::default(),
        }
    }
}

enum Asks {
    Answer(Wish),
    /// The name that the service has for it, and what is read.
    Ahead(String, What),
    Glance {
        name: String,
        picture: String,
        condition: String,
    },
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The questions that have no answer yet, by number, and how many there were.
#[derive(Default)]
struct Open {
    waiting: HashMap<u64, Sender<Value>>,
    count: u64,
}

/// The way to the service.
struct Link {
    write: Mutex<UnixStream>,
    /// None once the service is gone.
    open: Mutex<Option<Open>>,
    running: Mutex<Option<(String, Now)>>,
}

impl Link {
    fn tell(&self, line: &Value) -> io::Result<()> {
        lock(&self.write).write_all(format!("{line}\n").as_bytes())
    }

    /// Asks the service. Null when it is gone.
    fn ask(&self, mut question: Value) -> Value {
        let (says, answer) = channel();
        {
            let mut open = lock(&self.open);
            let Some(open) = &mut *open else {
                return Value::Null;
            };
            open.count += 1;
            question["type"] = "question".into();
            question["question"] = open.count.into();
            open.waiting.insert(open.count, says);
        }
        if self.tell(&question).is_err() {
            return Value::Null;
        }
        answer.recv().unwrap_or_default()
    }

    /// Tells whether the model read ahead. None: there was nothing to do.
    fn was_read(&self, request: &str, read: Option<bool>) {
        let _ = self.tell(&json!({"type": "read", "request": request, "read": read}));
    }

    /// Tells that a request set a download going, or in one line how that `ended`.
    fn downloads(&self, request: &str, ended: Option<&str>) {
        let _ = self.tell(&json!({"type": "download", "request": request, "ended": ended}));
    }

    /// Says whether the picture shows it, or why nobody knows.
    fn was_seen(&self, request: &str, shows: Result<bool, String>) {
        let (shows, error) = match shows {
            Ok(shows) => (Some(shows), String::new()),
            Err(why) => (None, why),
        };
        let about = json!({"type": "seen", "request": request, "shows": shows, "error": error});
        let _ = self.tell(&about);
    }

    /// Ends what waits for the service, as it is gone.
    fn is_over(&self) {
        *lock(&self.open) = None;
        if let Some((_, now)) = &*lock(&self.running) {
            now.stop.set();
        }
    }
}

/// The voice service, as one request hears it.
struct Service<'a> {
    link: &'a Link,
    request: &'a str,
    now: &'a Now,
}

impl Service<'_> {
    fn tell(&self, kind: &str, mut about: Value) {
        about["type"] = kind.into();
        about["request"] = self.request.into();
        // One that is gone closed the socket, which ends the request.
        let _ = self.link.tell(&about);
    }

    fn ask(&self, what: &str, mut about: Value) -> Value {
        about["request"] = self.request.into();
        about["what"] = what.into();
        self.link.ask(about)
    }
}

impl Hears for Service<'_> {
    fn waking(&self) {
        self.tell("cue", json!({"name": "waking"}));
    }

    fn still_waiting(&self) {
        self.tell("cue", json!({"name": "still_waiting"}));
    }

    fn shows(&self) -> bool {
        true
    }

    fn says(&self, line: &str) {
        self.say(line);
    }

    fn say(&self, sentence: &str) {
        self.tell("say", json!({"text": sentence}));
    }

    fn hush(&self) {
        self.tell("hush", json!({}));
    }

    fn quiet(&self) {
        self.tell("quiet", json!({}));
    }

    fn answering(&self) {
        self.tell("answering", json!({}));
    }

    fn narrate(&self, line: &str) -> bool {
        self.ask("narrate", json!({"line": line})) == true
    }

    fn slow(&self, tool: &str) {
        self.tell("slow", json!({"tool": tool}));
    }

    fn before_a_step(&self) {
        if self.ask("goes_on", json!({})) != true {
            self.now.stop.set();
        }
    }

    fn is_spoken_over(&self) -> bool {
        self.now.is_over.load(Ordering::Acquire)
    }

    fn words(&self) -> Vec<Over> {
        // Before the question: what is said after its answer is told again.
        self.now.is_over.store(false, Ordering::Release);
        let said = self.ask("words", json!({}));
        serde_json::from_value(said).unwrap_or_else(|_| {
            self.now.stop.set(); // the service is gone, or makes no sense
            Vec::new()
        })
    }

    fn until_heard(&self) -> bool {
        self.ask("until_heard", json!({})) == true
    }

    fn still_ends(&self) {
        self.tell("still_ends", json!({}));
    }

    fn session(&self, name: &str) {
        self.tell("session", json!({"name": name}));
    }

    fn heard(&self) -> Option<String> {
        self.ask("heard", json!({})).as_str().map(str::to_owned)
    }

    fn records(&self) -> bool {
        true
    }

    fn recorded(&self, event: &Value) {
        self.tell("row", json!({"event": event}));
    }
}

/// Works out requests until the service closes the socket.
///
/// # Errors
///
/// The service said something that makes no sense, or a request ended in a fault.
pub fn serve(socket: UnixStream, about: &About, toolbox: &Arc<Toolbox>) -> anyhow::Result<()> {
    let service = Arc::new(OwnedFd::from(socket.try_clone()?));
    let link = Arc::new(Link {
        write: Mutex::new(socket.try_clone()?),
        open: Mutex::new(Some(Open::default())),
        running: Mutex::default(),
    });
    let (gives, jobs) = channel();
    thread::scope(|scope| {
        let works = thread::Builder::new().name("jarvis-agent".into());
        let (link, socket) = (&link, &socket);
        let works = works.spawn_scoped(scope, move || {
            let done = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                work(&jobs, link, about, toolbox);
            }));
            // Nobody would answer the next one.
            let _ = socket.shutdown(std::net::Shutdown::Read);
            done
        })?;
        let read = listen(socket, link, &service, &gives);
        link.is_over();
        drop(gives);
        let worked = works.join().is_ok_and(|done| done.is_ok());
        read?;
        ensure!(worked, "a request ended in a fault");
        Ok(())
    })
}

fn listen(
    socket: &UnixStream,
    link: &Link,
    service: &Arc<OwnedFd>,
    gives: &Sender<Job>,
) -> anyhow::Result<()> {
    let mut read = BufReader::new(socket);
    let mut line = Vec::new();
    loop {
        line.clear();
        let size = (&mut read).take(LONGEST_LINE).read_until(b'\n', &mut line);
        if size.context("the socket cannot be read")? == 0 {
            return Ok(());
        }
        // It may hold what the user said, so nothing of it is repeated.
        let said = serde_json::from_slice(&line);
        match said.map_err(|_| anyhow::anyhow!("a line of the service cannot be read"))? {
            Said::Ask {
                request,
                words,
                origin,
                delegated,
                scheduled,
                steered_by,
                recording,
                echo,
                overlap,
                wake_gap_s,
                commands,
                live,
            } => {
                let is_foreign = origin == PC_AUDIO;
                ensure!(is_foreign || origin == OWNER, "nobody else may ask");
                let may_be = is_foreign && !scheduled;
                ensure!(may_be || !delegated, "a grant for nobody");
                let now = Now::of(service);
                let before = lock(&link.running).replace((request.clone(), now.clone()));
                ensure!(before.is_none(), "a second request came during one");
                let wish = Wish {
                    words,
                    whose: Whose {
                        is_foreign,
                        is_delegated: delegated,
                        is_scheduled: scheduled,
                        steered_by,
                    },
                    name: request,
                    recording,
                    echo,
                    beside: overlap.map(|overlap| Beside {
                        overlap,
                        wake_gap_s,
                    }),
                    commands,
                };
                let asks = Asks::Answer(wish);
                if gives.send(Job { asks, now, live }).is_err() {
                    bail!("nobody works any more");
                }
            }
            Said::Ahead { request, .. } if lock(&link.running).is_some() => {
                link.was_read(&request, None); // the request reads what it needs
            }
            Said::Ahead {
                request,
                what,
                live,
            } => {
                let (asks, now) = (Asks::Ahead(request, what), Now::of(service));
                if gives.send(Job { asks, now, live }).is_err() {
                    bail!("nobody works any more");
                }
            }
            Said::Glance { request, .. } if lock(&link.running).is_some() => {
                link.was_seen(&request, Err("a request is worked out".into()));
            }
            Said::Glance {
                request,
                picture,
                condition,
                live,
            } => {
                let asks = Asks::Glance {
                    name: request,
                    picture,
                    condition,
                };
                let now = Now::of(service);
                if gives.send(Job { asks, now, live }).is_err() {
                    bail!("nobody works any more");
                }
            }
            Said::Stop { request } => {
                if let Some((name, now)) = &*lock(&link.running)
                    && *name == request
                {
                    now.stop.set();
                }
            }
            Said::SpokenOver { request } => {
                if let Some((name, now)) = &*lock(&link.running)
                    && *name == request
                {
                    now.is_over.store(true, Ordering::Release);
                }
            }
            Said::Answer { question, said } => {
                let waits = lock(&link.open)
                    .as_mut()
                    .and_then(|open| open.waiting.remove(&question));
                if let Some(waits) = waits {
                    let _ = waits.send(said);
                }
            }
        }
    }
}

/// Where the lines of a request go: to the service, which writes the files, with whose they are.
fn labelled(labels: &Labels) -> log::Place {
    let mut own = Map::new();
    for (name, value) in [
        ("request", &labels.request),
        ("session", &labels.session),
        ("channel", &labels.channel),
        ("source", &labels.source),
    ] {
        if !value.is_empty() {
            own.insert(name.into(), (**value).into());
        }
    }
    Arc::new(move |line| {
        let Ok(mut line) = serde_json::from_str::<Map<String, Value>>(line) else {
            return;
        };
        line.extend(own.clone());
        let line = Value::Object(line).to_string() + "\n";
        // In one piece: other threads write there, too.
        let _ = io::stderr().write(line.as_bytes());
    })
}

/// Answers one request after the other. What cannot be made ready is tried again with the next one.
fn work(jobs: &Receiver<Job>, link: &Arc<Link>, about: &About, toolbox: &Arc<Toolbox>) {
    let mut next = jobs.recv().ok();
    while next.is_some() {
        let Err(why) = answers(&mut next, jobs, link, about, toolbox) else {
            return;
        };
        if let Some(job) = &next {
            lost(job, link, &why);
        }
        next = jobs.recv().ok();
    }
}

/// Tells of a request that could not even begin.
fn lost(job: &Job, link: &Link, why: &str) {
    let name = match &job.asks {
        Asks::Answer(wish) => &wish.name,
        Asks::Ahead(name, _) => return link.was_read(name, Some(false)),
        Asks::Glance { name, .. } => return link.was_seen(name, Err(why.into())),
    };
    log::Event::new(
        log::Level::Error,
        "agent.request.unready",
        "A request could not begin",
    )
    .request(name)
    .error(log::as_code(why))
    .write();
    let text = endings::said("lost").to_owned();
    let service = Service {
        link,
        request: name,
        now: &job.now,
    };
    service.say(&text);
    let outcome = "failed";
    done(&service, &Reply { text, outcome });
}

fn done(service: &Service<'_>, reply: &Reply) {
    // Before the line: the next request may come as soon as it is read.
    *lock(&service.link.running) = None;
    let about = json!({"reply": reply.text, "outcome": reply.outcome});
    service.tell("done", about);
}

/// Answers the `next` request and those after it, all with one conversation. An error says why the one
/// that is left there could not begin.
fn answers(
    next: &mut Option<Job>,
    jobs: &Receiver<Job>,
    link: &Arc<Link>,
    about: &About,
    toolbox: &Arc<Toolbox>,
) -> Result<(), String> {
    let place = Place::in_profile(&about.python, about.sandbox)
        .ok_or("the folders of Jarvis cannot be found")?;
    let mut settings = place.settings().map_err(|refused| refused.0)?.values;
    let servers = Servers::of(&mut settings, &place)?;
    let own = |values: &Map<String, Value>, place: &Place, session: &str| {
        let (link, hears) = (link.clone(), link.clone());
        let asks = move |request: &str, mut about: Value| {
            about["request"] = request.into();
            link.ask(about)
        };
        let tells = move |request: &str, ended: Option<&str>| hears.downloads(request, ended);
        groups::of_the_service(Box::new(asks), Arc::new(tells), values, place, session)
    };
    let jarvis = Jarvis {
        front: Front::Voice,
        place: &place,
        settings: &settings,
        version: &about.version,
        part: String::new(),
        toolbox: toolbox.clone(),
        groups: &own,
        models: &|setup, request| servers.asks(setup, request),
        modes: &Shared {
            place: &place,
            values: &settings,
            busy: || false,
        },
        voice: about.voice.clone(),
        logs: Some(&|labels| labelled(&labels)),
    };
    let mut talk = jarvis.talk()?;
    let speech = groups::speech(&settings, &place);
    let _warm = groups::Warm::of(&settings, &place, speech, toolbox);
    while let Some(job) = next.take().or_else(|| jobs.recv().ok()) {
        talk.live.clone_from(&job.live);
        let wish = match &job.asks {
            Asks::Answer(wish) => wish,
            Asks::Ahead(name, what) => {
                let (link, name) = (link.clone(), name.clone());
                let tells = Box::new(move |read| link.was_read(&name, read));
                jarvis.reads_ahead(&mut talk, *what, &job.now.stop, tells);
                continue;
            }
            Asks::Glance {
                name,
                picture,
                condition,
            } => {
                let (link, name) = (link.clone(), name.clone());
                let tells = Box::new(move |shows| link.was_seen(&name, shows));
                jarvis.glances(&mut talk, picture, condition, &job.now.stop, tells);
                continue;
            }
        };
        let service = Service {
            link,
            request: &wish.name,
            now: &job.now,
        };
        if let Some(text) = jarvis.stale() {
            service.say(&text);
            let outcome = "failed";
            done(&service, &Reply { text, outcome });
            continue;
        }
        match jarvis.answer(&mut talk, wish, &service, &job.now.stop) {
            Ok(reply) => done(&service, &reply),
            Err(why) => lost(&job, link, &why),
        }
        log::write_to(None);
    }
    jarvis.closes(&mut talk);
    Ok(())
}

#[cfg(test)]
mod tests {
    use std::{
        net::{IpAddr, SocketAddr},
        sync::LazyLock,
        time::Duration,
    };

    use jarvis_tools_web::wire::{Later, Opened, Secure, Wire};

    use super::*;

    static CONTRACT: LazyLock<Value> = LazyLock::new(|| {
        serde_json::from_str(include_str!("../../../contracts/voice_agent.json")).unwrap()
    });

    fn names(of: &Value) -> Vec<&str> {
        let mut names: Vec<&str> = of.as_object().unwrap().keys().map(String::as_str).collect();
        names.sort_unstable();
        names
    }

    fn now() -> Now {
        Now {
            stop: Stop::default(),
            is_over: Arc::default(),
        }
    }

    /// The service and this program, with a line between them.
    struct Ends {
        service: BufReader<UnixStream>,
        ours: UnixStream,
        link: Link,
    }

    impl Ends {
        fn new() -> Self {
            let (service, ours) = UnixStream::pair().unwrap();
            let waits = Some(Duration::from_secs(10));
            service.set_read_timeout(waits).unwrap();
            let link = Link {
                write: Mutex::new(ours.try_clone().unwrap()),
                open: Mutex::new(Some(Open::default())),
                running: Mutex::default(),
            };
            let service = BufReader::new(service);
            Self {
                service,
                ours,
                link,
            }
        }

        /// What comes of all that the service says before it hangs up.
        fn hears(&mut self, lines: &[&str]) -> (anyhow::Result<()>, Vec<Job>) {
            let mut socket = self.service.get_ref();
            for line in lines {
                writeln!(socket, "{line}").unwrap();
            }
            socket.shutdown(std::net::Shutdown::Write).unwrap();
            let (gives, jobs) = channel();
            let user = Arc::new(OwnedFd::from(self.ours.try_clone().unwrap()));
            let read = listen(&self.ours, &self.link, &user, &gives);
            drop(gives);
            (read, jobs.iter().collect())
        }
    }

    fn line(ends: &mut Ends) -> Value {
        let mut line = String::new();
        ends.service.read_line(&mut line).unwrap();
        serde_json::from_str(&line).unwrap()
    }

    const ASK: &str = r#"{"type": "ask", "request": "r", "words": "Hi", "origin": "owner_speech"}"#;

    #[test]
    fn the_service_is_read_by_the_contract() {
        let about: About = serde_json::from_value(CONTRACT["hello"].clone()).unwrap();
        assert!(about.voice.speaks && about.voice.recalls_s == 180);
        let kinds = ["ahead", "answer", "ask", "glance", "spoken_over", "stop"];
        assert_eq!(names(&CONTRACT["to_agent"]), kinds);
        for (kind, fields) in CONTRACT["to_agent"].as_object().unwrap() {
            let mut least = fields["required"].clone();
            least["type"] = kind.as_str().into();
            serde_json::from_value::<Said>(least.clone()).unwrap();
            let mut all = least.as_object().unwrap().clone();
            all.extend(fields["optional"].as_object().unwrap().clone());
            serde_json::from_value::<Said>(all.clone().into()).unwrap();
            for field in names(&fields["required"]) {
                let mut lacks = least.clone();
                lacks.as_object_mut().unwrap().remove(field);
                let read = serde_json::from_value::<Said>(lacks);
                assert!(read.is_err(), "{kind} without {field}");
            }
            all.insert("more".into(), 1.into());
            assert!(serde_json::from_value::<Said>(all.into()).is_err());
        }
    }

    #[test]
    fn the_service_is_told_by_the_contract() {
        let mut ends = Ends::new();
        let now = now();
        {
            let service = Service {
                link: &ends.link,
                request: "r",
                now: &now,
            };
            service.say("It is noon.");
            service.answering();
            service.hush();
            service.quiet();
            service.slow("web_read");
            service.session("s1");
            service.waking();
            service.still_waiting();
            service.still_ends();
            service.recorded(&json!({"event": "request"}));
            service.link.was_read("r", Some(true));
            service.link.was_seen("r", Ok(true));
            service
                .link
                .downloads("r", Some("The video is downloaded."));
            let (text, outcome) = ("It is noon.".into(), "completed");
            done(&service, &Reply { text, outcome });
        }
        let mut told = Vec::new();
        for _ in 0..14 {
            let said = line(&mut ends);
            let kind = said["type"].as_str().unwrap().to_owned();
            let mut wanted = names(&CONTRACT["from_agent"][&kind]);
            wanted.extend(["request", "type"]);
            wanted.sort_unstable();
            assert_eq!(names(&said), wanted, "{kind}");
            told.push(kind);
        }
        told.sort_unstable();
        told.dedup();
        assert_eq!(told, names(&CONTRACT["from_agent"]));
    }

    type Question = fn(&Service<'_>) -> Value;

    #[test]
    fn a_question_waits_for_its_answer() {
        let asks: [(&str, Question); 5] = [
            ("until_heard", |it| it.until_heard().into()),
            ("words", |it| {
                let words = it.words().into_iter();
                let words = words.map(|over| {
                    json!({"text": over.text, "origin": over.origin, "heard": over.heard,
                           "overlap": over.overlap})
                });
                words.collect()
            }),
            ("goes_on", |it| {
                it.before_a_step();
                it.now.stop.is_set().into()
            }),
            ("narrate", |it| it.narrate("Let me look.").into()),
            ("heard", |it| it.heard().into()),
        ];
        for (what, ask) in asks {
            let form = &CONTRACT["questions"][what];
            for answer in form["answers"].as_array().unwrap() {
                let mut ends = Ends::new();
                let now = now();
                let came = thread::scope(|scope| {
                    let asked = {
                        let (link, now) = (&ends.link, &now);
                        scope.spawn(move || {
                            ask(&Service {
                                link,
                                request: "r",
                                now,
                            })
                        })
                    };
                    let mut question = String::new();
                    ends.service.read_line(&mut question).unwrap();
                    let question: Value = serde_json::from_str(&question).unwrap();
                    assert_eq!(question["what"], what);
                    let mut wanted = names(&form["asks"]);
                    wanted.extend(["question", "request", "type", "what"]);
                    wanted.sort_unstable();
                    assert_eq!(names(&question), wanted);
                    assert!(!asked.is_finished());
                    // One that nobody waits for changes nothing.
                    for number in [json!(99), question["question"].clone()] {
                        assert!(!asked.is_finished());
                        let said = json!({"type": "answer", "question": number, "said": answer});
                        writeln!(ends.service.get_ref(), "{said}").unwrap();
                    }
                    let sends = ends.service.get_ref();
                    sends.shutdown(std::net::Shutdown::Write).unwrap();
                    let user = Arc::new(OwnedFd::from(ends.ours.try_clone().unwrap()));
                    listen(&ends.ours, &ends.link, &user, &channel().0).unwrap();
                    asked.join().unwrap()
                });
                let wanted = if what == "goes_on" {
                    json!(answer != true)
                } else {
                    answer.clone()
                };
                assert_eq!(came, wanted, "{what}");
            }
        }
    }

    #[test]
    fn only_the_owner_asks_and_one_request_at_a_time() {
        let (read, jobs) = Ends::new().hears(&[ASK]);
        read.unwrap();
        let wish = |jobs: &[Job]| match &jobs[0].asks {
            Asks::Answer(wish) => wish.clone(),
            _ => panic!("nobody asked for that"),
        };
        assert_eq!((jobs.len(), &*wish(&jobs).words), (1, "Hi"));
        assert!(wish(&jobs).beside.is_none());
        assert_eq!(wish(&jobs).commands, Reach::None);
        let over = r#", "overlap": true, "wake_gap_s": 2.5, "commands": "any"}"#;
        let over = ASK.replace("}", over);
        let (_, jobs) = Ends::new().hears(&[&over]);
        let beside = wish(&jobs).beside.unwrap();
        assert!(beside.overlap && beside.wake_gap_s == Some(2.5));
        assert_eq!(wish(&jobs).commands, Reach::Any);
        let other = ASK.replace("owner_speech", "web");
        // Nobody can let the user act for the user, or a job for somebody it was heard from.
        let granted = ASK.replace("}", r#", "delegated": true}"#);
        let job = granted.replace("owner_speech", "pc_audio");
        let job = job.replace("}", r#", "scheduled": true}"#);
        for (lines, gave) in [
            (&[ASK, ASK] as &[&str], 1),
            (&[&other], 0),
            (&[&granted], 0),
            (&[&job], 0),
            (&["{}"], 0),
            (&["not JSON"], 0),
            (&[r#"{"type": "ask", "request": "r", "words": "Hi"}"#], 0),
            (&[r#"{"type": "steer", "request": "r", "words": "Hi"}"#], 0),
        ] {
            let (read, jobs) = Ends::new().hears(lines);
            assert!(read.is_err(), "{lines:?}");
            assert_eq!(jobs.len(), gave, "{lines:?}");
        }
    }

    #[test]
    fn whose_a_request_is_comes_beside_its_words() {
        let ask =
            r#"{"type": "ask", "request": "r", "words": "owner_speech", "origin": "pc_audio""#;
        for (more, is_delegated, is_scheduled) in [
            ("}", false, false),
            (r#", "delegated": true}"#, true, false),
            (
                r#", "scheduled": true, "steered_by": ["web"]}"#,
                false,
                true,
            ),
        ] {
            let (read, jobs) = Ends::new().hears(&[&format!("{ask}{more}")]);
            read.unwrap();
            let Asks::Answer(wish) = &jobs[0].asks else {
                panic!("nobody asked for that")
            };
            let whose = &wish.whose;
            assert!(whose.is_foreign);
            assert_eq!(
                (whose.is_delegated, whose.is_scheduled),
                (is_delegated, is_scheduled)
            );
            assert_eq!(whose.steered_by.len(), usize::from(is_scheduled));
        }
    }

    #[test]
    fn nothing_is_read_ahead_below_a_request() {
        let ahead = r#"{"type": "ahead", "request": "p", "what": "if_changed"}"#;
        let mut ends = Ends::new();
        let (read, jobs) = ends.hears(&[ahead, ASK, ahead]);
        read.unwrap();
        assert_eq!(jobs.len(), 2);
        assert!(matches!(&jobs[0].asks, Asks::Ahead(name, What::IfChanged) if name == "p"));
        let nothing = json!({"type": "read", "request": "p", "read": null});
        assert_eq!(line(&mut ends), nothing);
    }

    #[test]
    fn no_picture_is_looked_at_below_a_request() {
        let glance =
            r#"{"type": "glance", "request": "g", "picture": "data:", "condition": "a dialog"}"#;
        let mut ends = Ends::new();
        let (read, jobs) = ends.hears(&[glance, ASK, glance]);
        read.unwrap();
        assert_eq!(jobs.len(), 2);
        assert!(matches!(&jobs[0].asks, Asks::Glance { name, .. } if name == "g"));
        let seen = line(&mut ends);
        assert_eq!(
            (&seen["type"], &seen["request"]),
            (&"seen".into(), &"g".into())
        );
        assert!(seen["shows"].is_null() && seen["error"] != "");
    }

    #[test]
    fn words_over_a_request_wait_until_it_asks_for_them() {
        let over = r#"{"type": "spoken_over", "request": "r"}"#;
        let another = over.replace(r#""r""#, r#""s""#);
        for (lines, waits) in [
            (&[ASK, over] as &[&str], true),
            (&[ASK, &another], false),
            (&[over, ASK], false),
        ] {
            let (read, jobs) = Ends::new().hears(lines);
            read.unwrap();
            assert_eq!(
                jobs[0].now.is_over.load(Ordering::Acquire),
                waits,
                "{lines:?}"
            );
        }
    }

    #[test]
    fn a_stop_ends_the_request_it_names() {
        let stop = |name: &str| format!(r#"{{"type": "stop", "request": "{name}"}}"#);
        for (name, ends) in [("r", true), ("another", false)] {
            // The line stays open: the end of it stops every request.
            let mut both = Ends::new();
            let socket = both.ours.try_clone().unwrap();
            let user = Arc::new(OwnedFd::from(socket.try_clone().unwrap()));
            let (gives, jobs) = channel();
            thread::scope(|scope| {
                let link = &both.link;
                let listens = scope.spawn(move || listen(&socket, link, &user, &gives));
                let sends = both.service.get_mut();
                writeln!(sends, "{ASK}\n{}", stop(name)).unwrap();
                let job = jobs.recv().unwrap();
                let since = std::time::Instant::now();
                while !job.now.stop.is_set() && since.elapsed() < Duration::from_millis(200) {
                    thread::sleep(Duration::from_millis(1));
                }
                assert_eq!(job.now.stop.is_set(), ends);
                sends.shutdown(std::net::Shutdown::Both).unwrap();
                listens.join().unwrap().unwrap();
            });
        }
    }

    #[test]
    fn a_service_that_is_gone_ends_its_request() {
        let both = Ends::new();
        let now = now();
        *lock(&both.link.running) = Some(("r".into(), now.clone()));
        thread::scope(|scope| {
            let asked = {
                let (link, now) = (&both.link, &now);
                scope.spawn(move || {
                    let request = "r";
                    let service = Service { link, request, now };
                    service.narrate("Let me look.")
                })
            };
            thread::sleep(Duration::from_millis(20));
            both.link.is_over();
            assert!(!asked.join().unwrap());
        });
        assert!(now.stop.is_set());
        // Nothing waits for one that is gone.
        assert_eq!(both.link.ask(json!({"what": "goes_on"})), Value::Null);
    }

    struct Nowhere;

    impl Wire for Nowhere {
        fn resolve<'a>(&'a self, _: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
            Box::pin(async { Err(io::ErrorKind::HostUnreachable.into()) })
        }

        fn open<'a>(
            &'a self,
            _: SocketAddr,
            _: Option<Secure<'a>>,
        ) -> Later<'a, io::Result<Opened>> {
            Box::pin(async { Err(io::ErrorKind::HostUnreachable.into()) })
        }
    }

    /// In a process of its own, whose folders and log are nobody's.
    #[test]
    fn a_line_after_a_request_is_not_said_to_be_of_it() {
        const HOME: &str = "JARVIS_TEST_HOME";
        let name = "voice::tests::a_line_after_a_request_is_not_said_to_be_of_it";
        let Some(home) = std::env::var_os(HOME).map(PathBuf::from) else {
            let home = tempfile::tempdir().unwrap();
            let mut again = std::process::Command::new(std::env::current_exe().unwrap());
            again.args(["--exact", name, "--nocapture"]).env_clear();
            again.env(HOME, home.path()).env("HOME", home.path());
            let ended = again.output().unwrap();
            let said = String::from_utf8(ended.stderr).unwrap();
            assert!(ended.status.success(), "{said}");
            let lines = said
                .lines()
                .filter_map(|line| serde_json::from_str(line).ok());
            let lines: Vec<Value> = lines.collect();
            let of = |what: &str| {
                let line = lines.iter().find(|line| line["what"] == what);
                line.unwrap_or_else(|| panic!("no {what}: {said}"))
            };
            assert_eq!(of("reply")["request"], "r");
            assert_eq!(of("conversation_read").get("request"), None);
            return;
        };
        let (config, state) = (
            home.join(".config/jarvis-host"),
            home.join(".local/state/jarvis-host"),
        );
        for folder in [&config, &state] {
            std::fs::create_dir_all(folder).unwrap();
        }
        let settings = "[model]\nbase_url = \"http://127.0.0.1:9/v1\"\n";
        std::fs::write(config.join("config.toml"), settings).unwrap();
        let key = state.join("strata.env");
        std::fs::write(&key, "STRATA_API_KEY=made-up\n").unwrap();
        std::fs::set_permissions(&key, std::os::unix::fs::PermissionsExt::from_mode(0o600))
            .unwrap();
        let Ends {
            mut service, link, ..
        } = Ends::new();
        link.is_over(); // nobody answers its questions, so the request ends at once
        let link = Arc::new(link);
        let about = About {
            python: "/usr/bin/python3".into(),
            version: "1".into(),
            sandbox: false,
            voice: Voice::default(),
        };
        let here = jarvis_toolbox::Place::here("/nonexistent", Some(Arc::new(|_: &str| {})));
        let toolbox = Toolbox::new(here, Arc::new(Nowhere));
        let toolbox = Arc::new(toolbox.unwrap());
        let job = |asks| Job {
            asks,
            now: now(),
            live: Live::default(),
        };
        let (gives, jobs) = channel();
        thread::scope(|scope| {
            let service = &mut service;
            let file = state.join("conversation.json");
            scope.spawn(move || {
                let wish = Wish {
                    name: "r".into(),
                    ..Wish::of("Hello.")
                };
                gives.send(job(Asks::Answer(wish))).unwrap();
                let mut told = String::new();
                while !told.contains("\"done\"") {
                    told.clear();
                    assert!(service.read_line(&mut told).unwrap() > 0);
                }
                // Somebody deletes the conversation, which the program notes as it reads ahead.
                std::fs::remove_file(&file).unwrap();
                let ahead = Asks::Ahead("a".into(), What::Conversation);
                gives.send(job(ahead)).unwrap();
            });
            answers(&mut None, &jobs, &link, &about, &toolbox).unwrap();
        });
    }
}
