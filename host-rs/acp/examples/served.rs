//! `jarvisctl acp` for tests: the protocol on standard input and output, with a test behind it that
//! plays the agents, the announcements and T3 Code. Each time one of them is asked, it is over a
//! connection of its own to the test's socket, in lines of JSON: `served <socket> <settings>`.

use std::{
    collections::BTreeSet,
    env,
    io::{self, BufRead as _, BufReader, Write as _},
    net::Shutdown,
    os::unix::net::{UnixListener, UnixStream},
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    thread,
    time::Duration,
};

use base64::{Engine as _, engine::general_purpose::STANDARD};
use jarvis_acp::{
    Agent, Agents, Announcement, Connection, Delivery, Feed, Limits, Mode, News, Picture, Planned,
    Progress, Pushes, Reply, Setup, T3, Task, Unmade, claim,
};
use serde_json::{Value, json};

struct Line(BufReader<UnixStream>);

impl Line {
    fn send(&mut self, value: &Value) -> io::Result<()> {
        self.0.get_mut().write_all(format!("{value}\n").as_bytes())
    }

    fn read(&mut self) -> io::Result<Value> {
        let mut line = String::new();
        self.0.read_line(&mut line)?;
        Ok(serde_json::from_str(&line)?)
    }
}

#[derive(Clone)]
struct Test(PathBuf);

impl Test {
    fn ask(&self, call: &Value) -> io::Result<Line> {
        let mut line = Line(BufReader::new(UnixStream::connect(&self.0)?));
        line.send(call)?;
        Ok(line)
    }

    /// What came of a call. A failure is an error in the test's words.
    fn call(&self, call: &Value) -> Result<Value, String> {
        self.with(call, |_| Value::Null)
    }

    /// The same, with somebody who hears what the test says before that.
    fn with(&self, call: &Value, heard: impl Fn(&Value) -> Value) -> Result<Value, String> {
        let broken = |error: io::Error| error.to_string();
        let mut line = self.ask(call).map_err(broken)?;
        loop {
            let mut said = line.read().map_err(broken)?;
            if let Some(done) = said.get_mut("done") {
                return Ok(done.take());
            }
            if let Some(why) = said["failed"].as_str() {
                return Err(why.into());
            }
            line.send(&heard(&said)).map_err(broken)?;
        }
    }
}

impl Agents for Test {
    fn open(&self, session: &str, mode: &str) -> Result<Arc<dyn Agent>, Unmade> {
        let call = json!({"call": "open", "session": session, "mode": mode});
        let made = self.call(&call).map_err(|_| Unmade::Failed)?;
        if let Some(why) = made["because"].as_str() {
            return Err(Unmade::Because(why.into()));
        }
        Ok(Arc::new(Played {
            test: self.clone(),
            number: made["agent"].clone(),
            planned: Mutex::default(),
        }))
    }

    fn picture(&self, bytes: Vec<u8>, name: &str) -> Result<Picture, String> {
        let bytes = STANDARD.encode(bytes);
        let made = self.call(&json!({"call": "picture", "bytes": bytes, "name": name}))?;
        let side = |name: &str| made[name].as_u64().unwrap_or_default() as u32;
        Ok(Picture {
            name: words(&made["name"]),
            mime: words(&made["mime"]),
            bytes: STANDARD.decode(words(&made["bytes"])).unwrap_or_default(),
            width: side("width"),
            height: side("height"),
        })
    }

    fn audit(&self, event: Value) {
        let _ = self.call(&json!({"call": "audit", "event": event}));
    }
}

fn words(value: &Value) -> String {
    value.as_str().unwrap_or_default().into()
}

struct Played {
    test: Test,
    number: Value,
    planned: Mutex<Option<Planned>>,
}

impl Played {
    fn call(&self, call: &str, with: &Value, reply: Option<&Reply<'_>>) -> Result<Value, String> {
        let asked = json!({"call": call, "agent": self.number, "with": with});
        self.test.with(&asked, |said| self.heard(said, reply))
    }

    fn heard(&self, said: &Value, reply: Option<&Reply<'_>>) -> Value {
        if let Some(tasks) = said["plan"].as_array() {
            let task = |task: &Value| Task {
                content: words(&task["content"]),
                status: words(&task["status"]),
            };
            let tasks: Vec<_> = tasks.iter().map(task).collect();
            let planned = self.planned.lock().unwrap().clone();
            planned.unwrap()(&tasks);
            return Value::Null;
        }
        let (reply, value) = (reply.unwrap(), &said["value"]);
        match said["hook"].as_str().unwrap() {
            "cancelled" => return reply.is_stopped().into(),
            "draft" => reply.draft(value.as_str().unwrap()),
            "note" => reply.note(value.as_str().unwrap()),
            "waking" => reply.waking(),
            "still_waiting" => reply.still_waking(),
            "recorded" => reply.recorded(value),
            "progress" => reply.progress(&Progress {
                doing: words(&value["doing"]),
                tokens: value["tokens"].as_u64().unwrap(),
                rate: value["rate"].as_f64().unwrap(),
            }),
            other => panic!("no such hook: {other}"),
        }
        Value::Null
    }

    fn tell(&self, call: &str, with: &Value) {
        let _ = self.call(call, with, None);
    }
}

impl Agent for Played {
    fn answer(
        &self,
        words: &str,
        pictures: &[Picture],
        reply: &Reply<'_>,
    ) -> Result<String, String> {
        let picture = |picture: &Picture| {
            json!({
                "name": picture.name,
                "mime": picture.mime,
                "bytes": STANDARD.encode(&picture.bytes),
                "width": picture.width,
                "height": picture.height,
            })
        };
        let pictures: Vec<_> = pictures.iter().map(picture).collect();
        let asked = json!({"words": words, "pictures": pictures});
        let answer = self.call("answer_request", &asked, Some(reply))?;
        Ok(answer.as_str().ok_or("TypeError")?.into())
    }

    fn set_effort(&self, effort: &str) {
        self.tell("set_effort", &effort.into());
    }

    fn set_folder(&self, folder: &str) {
        self.tell("set_folder", &folder.into());
    }

    fn follow(&self, planned: Planned) {
        *self.planned.lock().unwrap() = Some(planned);
        self.tell("follow_plan", &Value::Null);
    }

    fn save(&self, file: &Path) -> io::Result<()> {
        let saved = self.call("save", &json!(file), None);
        saved.map(drop).map_err(io::Error::other)
    }

    fn load(&self, file: &Path) {
        self.tell("load", &json!(file));
    }

    fn history(&self) -> Vec<(String, String)> {
        let history = self.call("history", &Value::Null, None);
        serde_json::from_value(history.unwrap_or_default()).unwrap_or_default()
    }

    fn forget(&self) {
        self.tell("forget", &Value::Null);
    }
}

fn item(value: &Value) -> Announcement {
    Announcement {
        id: value["id"].as_i64().unwrap(),
        at: value["at"].as_f64().unwrap(),
        kind: words(&value["kind"]),
        words: words(&value["text"]),
    }
}

impl News for Test {
    fn follow(&self) -> io::Result<Option<Box<dyn Feed>>> {
        let mut line = self.ask(&json!({"call": "follow"}))?;
        Ok((line.read()? == true).then(|| Box::new(line) as Box<dyn Feed>))
    }
}

impl Feed for Line {
    fn next(&mut self) -> Option<Announcement> {
        self.read().ok().map(|said| item(&said))
    }

    fn closer(&self) -> Box<dyn Fn() + Send + Sync> {
        let stream = self.0.get_ref().try_clone().unwrap();
        Box::new(move || {
            let _ = stream.shutdown(Shutdown::Both);
        })
    }
}

impl Pushes for Test {
    fn push(
        &self,
        item: &Announcement,
        projects: &BTreeSet<String>,
    ) -> io::Result<BTreeSet<String>> {
        let item = json!({"id": item.id, "at": item.at, "kind": item.kind, "text": item.words});
        let call = json!({"call": "push", "item": item, "projects": projects});
        let sent = self.call(&call).map_err(io::Error::other)?;
        Ok(serde_json::from_value(sent)?)
    }

    fn is_marked(&self, prompt: &str) -> bool {
        let call = json!({"call": "marked", "prompt": prompt});
        self.call(&call).unwrap() == true
    }

    fn verified(&self, prompt: &str) -> Option<Delivery> {
        let call = json!({"call": "verified", "prompt": prompt});
        let item = self.call(&call).unwrap();
        Some(Delivery {
            id: item["id"].as_i64()?,
            at: item["at"].as_i64()?,
            words: words(&item["text"]),
        })
    }
}

/// Answers the test's own questions: what waits in a session, and closing.
fn look(at: &Path, connection: &Arc<Connection>) -> io::Result<()> {
    let questions = UnixListener::bind(at)?;
    let connection = Arc::clone(connection);
    thread::spawn(move || {
        for asked in questions.incoming().flatten() {
            let mut line = Line(BufReader::new(asked));
            let asked = line.read().unwrap();
            let session = asked["waiting"].as_str();
            if session.is_none() {
                connection.close();
            }
            let said = session.and_then(|id| connection.waiting(id));
            let _ = line.send(&json!(said));
        }
    });
    Ok(())
}

fn main() -> io::Result<()> {
    let (source, out) = claim()?;
    let mut args = env::args().skip(1);
    let test = Test(args.next().unwrap().into());
    let given: Value = serde_json::from_str(&args.next().unwrap())?;
    let limit = |name: &str, usual: usize| given[name].as_u64().map_or(usual, |most| most as usize);
    let wait = |name: &str, usual| given[name].as_f64().map_or(usual, Duration::from_secs_f64);
    let usual = Limits::default();
    let mode = |mode: &Value| Mode {
        id: words(&mode["id"]),
        name: words(&mode["name"]),
        about: words(&mode["about"]),
        effort: words(&mode["effort"]),
    };
    let folder = |name: &str| given[name].as_str().map(PathBuf::from);
    let mut pushes: Option<Arc<dyn Pushes>> = None;
    if given["pushes"] == true {
        pushes = Some(Arc::new(test.clone()));
    }
    if let Some(state) = folder("t3_state") {
        pushes = Some(Arc::new(T3 {
            command: words(&given["t3_command"]),
            provider: words(&given["t3_provider"]),
            state,
            home: folder("t3_home").unwrap_or_default(),
            is_on: given["t3_is_on"] == true,
        }));
    }
    let news = given["news"] == true;
    let setup = Setup {
        agents: Arc::new(test.clone()),
        version: words(&given["version"]),
        modes: given["modes"]
            .as_array()
            .unwrap()
            .iter()
            .map(mode)
            .collect(),
        kept: folder("kept"),
        news: news.then(|| Arc::new(test.clone()) as Arc<dyn News>),
        pushes,
        limits: Limits {
            line: limit("line", usual.line),
            sessions: limit("sessions", usual.sessions),
            kept: limit("most_kept", usual.kept),
            stopped: wait("stopped_s", usual.stopped),
            close: wait("close_s", usual.close),
            feed: wait("feed_s", usual.feed),
        },
    };
    let connection = Arc::new(Connection::new(out, setup));
    look(&test.0.with_extension("asked"), &connection)?;
    connection.serve(source)
}
