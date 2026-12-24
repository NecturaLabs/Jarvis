//! Jarvis in a home that was made up, as the voice service or a window has him. The model answers by a
//! script, and a test may change the limits, so that none waits for minutes.
#![allow(dead_code, reason = "no test needs all of it")]

use std::{
    fs, io,
    path::Path,
    sync::{Arc, Mutex},
};

use jarvis_agent::{
    call::Whose,
    conversation::Conversation,
    limits::Limits,
    request::{Groups, Jarvis, Mark, Modes, Reply, Wish},
    run::Hears,
    setup::Setup,
    talk::Talk,
    tool::{Asked, Done, Failed, Group},
};
use jarvis_logs::Labels;
use jarvis_operations::{Front, Voice};
use jarvis_program::log;
use jarvis_services::{Mode, Place};
use jarvis_system::scope::Stop;
use jarvis_toolbox::Toolbox;
use serde_json::{Map, Value};

use super::{
    home::{Home, Nowhere},
    script::{Answers, Script, Scripted},
};

struct Quiet;

impl Hears for Quiet {}

/// Changes the mode at once.
struct Changes(Mutex<Mode>);

impl Modes for Changes {
    fn current(&self) -> Mode {
        *self.0.lock().unwrap()
    }

    fn switch(&self, to: Mode, _: &dyn Fn(&str), mark: &Mark<'_>) -> Result<(), String> {
        *self.0.lock().unwrap() = to;
        mark.hold();
        Ok(())
    }
}

/// Where the lines of a request go, by whose they are.
pub type Logs<'a> = &'a (dyn Fn(Labels) -> log::Place + Sync);

/// How a test has Jarvis.
pub struct With<'a> {
    pub front: Front,
    pub groups: &'a Groups<'a>,
    pub logs: Option<Logs<'a>>,
}

pub struct Bench<'a> {
    pub jarvis: &'a Jarvis<'a>,
    pub model: &'a Scripted,
}

impl With<'_> {
    pub fn does<T>(
        &self,
        home: &Home,
        answers: Vec<Answers>,
        does: impl FnOnce(&Bench<'_>) -> T,
    ) -> T {
        let model = Arc::new(Scripted {
            answers: Mutex::new(answers.into()),
            asked: Mutex::default(),
            is_loaded: Some(true),
        });
        let here = jarvis_toolbox::Place::here("/nonexistent", Some(Arc::new(|_: &str| {})));
        let settings = home.place.settings().unwrap().values;
        let lent = model.clone();
        let jarvis = Jarvis {
            front: self.front,
            place: &home.place,
            settings: &settings,
            version: "1",
            part: "part".into(),
            toolbox: Arc::new(Toolbox::new(here, Arc::new(Nowhere::default())).unwrap()),
            groups: self.groups,
            models: &move |_, _| Ok(Box::new(lent.clone())),
            modes: &Changes(Mutex::new(Mode::Normal)),
            voice: Voice::default(),
            logs: self.logs,
        };
        does(&Bench {
            jarvis: &jarvis,
            model: &model,
        })
    }
}

/// Tools that all do the same, and are made anew for each conversation.
pub fn all_do<F>(does: F) -> impl Fn(&Map<String, Value>, &Place, &str) -> Vec<Box<dyn Group>>
where
    F: Fn(&Asked<'_>) -> Result<Done, Failed> + Clone + Send + Sync + 'static,
{
    move |_, _, _| vec![Box::new(Script(Box::new(does.clone())))]
}

pub fn done(_: &Asked<'_>) -> Result<Done, Failed> {
    Ok(Done::of("Fine."))
}

/// The voice service, with these tools.
pub fn voice<T>(
    home: &Home,
    groups: &Groups<'_>,
    answers: Vec<Answers>,
    does: impl FnOnce(&Bench<'_>) -> T,
) -> T {
    let with = With {
        front: Front::Voice,
        groups,
        logs: None,
    };
    with.does(home, answers, does)
}

impl Bench<'_> {
    /// A conversation in memory alone, with the limits that `changes` leaves in both modes.
    pub fn talk(&self, changes: impl Fn(&mut Limits)) -> Talk {
        self.talk_in(changes, None)
    }

    /// The same, kept in the file of this folder until nobody went on for so many seconds.
    pub fn talk_in(&self, changes: impl Fn(&mut Limits), file: Option<(&Path, f64)>) -> Talk {
        let setup = |mode| {
            let Jarvis {
                front,
                place,
                settings,
                version,
                voice,
                ..
            } = self.jarvis;
            let setup = Setup::of(*front, mode, false, settings, place, version, voice);
            let mut setup = setup.unwrap();
            changes(&mut setup.limits);
            setup
        };
        Talk::with([Mode::Normal, Mode::Coding].map(setup).into(), file)
    }

    pub fn says(&self, talk: &mut Talk, words: &str, whose: Whose) -> Reply {
        self.hears(talk, words, whose, &Quiet)
    }

    pub fn hears(&self, talk: &mut Talk, words: &str, whose: Whose, hears: &dyn Hears) -> Reply {
        let wish = Wish {
            whose,
            ..Wish::of(words)
        };
        self.jarvis
            .answer(talk, &wish, hears, &Stop::default())
            .unwrap()
    }

    /// The messages of each question that the model was asked.
    pub fn asked(&self) -> Vec<Vec<Value>> {
        let asked = self.model.asked.lock().unwrap();
        let asked = asked.iter().map(|it| it["messages"].as_array().unwrap());
        asked.cloned().collect()
    }

    /// The names of what the toolbox keeps of conversations that looked something up on the web.
    pub fn web_remembers(&self) -> usize {
        let names = self.jarvis.toolbox.remembers();
        names.iter().filter(|name| name.starts_with("web-")).count()
    }
}

pub fn users() -> Whose {
    Whose::default()
}

pub fn heard() -> Whose {
    Whose {
        is_foreign: true,
        ..users()
    }
}

pub fn due() -> Whose {
    Whose {
        is_scheduled: true,
        ..users()
    }
}

pub fn text<'v>(line: &'v Value, name: &str) -> &'v str {
    line[name].as_str().unwrap_or_default()
}

pub fn roles(messages: &[Value]) -> Vec<&str> {
    messages.iter().map(|it| text(it, "role")).collect()
}

/// What the model reads last.
pub fn last(messages: &[Value]) -> &str {
    text(messages.last().unwrap(), "content")
}

pub fn requests(talk: &Conversation) -> Vec<&str> {
    talk.turns.iter().map(|turn| &*turn.request).collect()
}

fn lines(folder: &Path) -> io::Result<Vec<Value>> {
    let mut files: Vec<_> = fs::read_dir(folder)?
        .map(|entry| entry.unwrap().path())
        .filter(|path| path.extension().is_some_and(|it| it == "jsonl"))
        .collect();
    files.sort_by_key(|path| fs::metadata(path).unwrap().modified().unwrap());
    let read = |path| fs::read_to_string(path).unwrap();
    let text: String = files.iter().map(read).collect();
    let lines = text.lines().map(|line| serde_json::from_str(line).unwrap());
    Ok(lines.collect())
}

/// The audit log, of these events alone.
pub fn audit(home: &Home, event: &str) -> Vec<Map<String, Value>> {
    let lines = lines(Path::new(&home.place.state)).unwrap_or_default();
    let lines = lines.into_iter().filter(|line| line["event"] == event);
    lines
        .map(|line| line.as_object().unwrap().clone())
        .collect()
}

/// The lines of all sessions, those of the oldest first.
pub fn transcript(home: &Home) -> Vec<Value> {
    lines(&Path::new(&home.place.state).join("transcripts")).unwrap_or_default()
}

/// The session of each reply that is kept, with the reply.
pub fn replies_kept(kept: &[Value]) -> Vec<(&str, &str)> {
    let replies = kept.iter().filter(|line| line["subtype"] == "reply");
    replies
        .map(|line| (text(line, "sessionId"), text(line, "content")))
        .collect()
}
