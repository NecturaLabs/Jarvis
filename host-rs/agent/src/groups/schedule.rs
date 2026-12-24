//! Reminders and requests for later (`jarvis_host/schedule.py`). The toolbox reads and changes their
//! file. What it learned of the file is kept here, and it is told again with each call.

use std::{
    fs, io,
    path::{Path, PathBuf},
    sync::{LazyLock, Mutex, PoisonError},
    time::Duration,
};

use jarvis_schedule::memory::Memory;
use jarvis_services::Place;
use jarvis_system::{service, until::Until};
use serde_json::{Value, json};

use crate::tool::{Asked, Done, Facts, Failed, Group, How, Nobody, OWN};

const ADDS: &str = "schedule_add";
const LISTS: &str = "schedule_list";
const CANCELS: &str = "schedule_cancel";
/// The toolbox keeps nothing between two of these calls.
const SESSION: &str = "schedule";
/// For the toolbox to write the file and answer, once it may no longer begin to.
const ANSWER: Duration = Duration::from_secs(1);
/// Words that may be another's: those of a job.
const ORIGIN: &str = "model";

static FACTS: LazyLock<Value> = LazyLock::new(|| {
    let facts = include_str!("../../../../contracts/schedule.json");
    serde_json::from_str(facts).expect("the facts of the schedule are JSON")
});

pub struct Schedule {
    file: PathBuf,
    memory: Mutex<Memory>,
}

/// Whether the voice service runs, which says what is due. One that has no room for another who asks does.
fn has_voice(socket: &Path) -> bool {
    match service::connect(socket) {
        Ok(_) => true,
        Err(full) => full.kind() == io::ErrorKind::WouldBlock,
    }
}

fn lost() -> Failed {
    let words = FACTS["unread"]["lost"].as_str().unwrap_or_default();
    Failed::new(How::Uncertain, words)
}

/// What is said of a call that failed, where its end was not seen.
fn told(tool: &str, failed: Failed) -> Failed {
    match (failed.how, tool) {
        // It only reads.
        (How::Uncertain, LISTS) => Failed::new(How::Failed, failed.why),
        // What it was to do is said in the words of a job.
        (How::Uncertain, CANCELS) => failed.said_by(ORIGIN, ""),
        _ => failed,
    }
}

impl Schedule {
    pub fn new(place: &Place) -> Self {
        Self {
            file: PathBuf::from(&place.state).join("schedule.json"),
            memory: Mutex::default(),
        }
    }

    fn is_there(&self) -> bool {
        fs::symlink_metadata(&self.file).is_ok()
    }

    /// Has the toolbox do a call, and keeps what it says of the file.
    fn ask(&self, asked: &Asked<'_>, name: &str) -> Result<Value, Failed> {
        let wait = FACTS["limits"]["wait_s"].as_f64().unwrap_or_default();
        let within = Duration::from_secs_f64(2.0 * wait);
        let request = &asked.moment.request;
        let mut outside: Vec<_> = request.outside.iter().collect();
        outside.sort_unstable();
        // Two calls at once would each forget what the other learned.
        let mut memory = self.memory.lock().unwrap_or_else(PoisonError::into_inner);
        let has_voice = || asked.desk.is_service || has_voice(&service::socket("control.sock"));
        let setting = json!({
            "file": self.file,
            "wait": wait,
            "until": Until::after(within.saturating_sub(ANSWER)),
            "twelve_hour": asked.desk.values["clock"]["twelve_hour"],
            "voice": name == ADDS && has_voice(),
            "caller": {
                "foreign": request.foreign,
                "scheduled": request.scheduled,
                "overlap": request.overlap,
                "outside": outside,
            },
            "memory": *memory,
        });
        let was_there = self.is_there();
        let args = json!(asked.args);
        let answer = asked
            .desk
            .ask(name, args, setting, within, SESSION, Nobody)
            .done(&lost().why);
        let answer = answer.and_then(|mut said| {
            *memory = serde_json::from_value(said["memory"].take()).map_err(|_| lost())?;
            if let Some(why) = said["failed"].as_str() {
                return Err(Failed::new(How::Failed, why));
            }
            Ok(said["done"].take())
        });
        if matches!(&answer, Err(failed) if failed.how == How::Uncertain)
            && was_there
            && !self.is_there()
        {
            // It set a damaged file aside, and nobody else knows that yet.
            memory.lost = true;
        }
        answer
    }
}

impl Group for Schedule {
    fn has(&self, tool: &str) -> bool {
        [ADDS, LISTS, CANCELS].contains(&tool)
    }

    /// Text from outside could set a request that acts again and again on its own. A reminder only says
    /// words.
    fn facts(&self, asked: &Asked<'_>) -> Result<Facts, Failed> {
        let request = &asked.moment.request;
        let is_serious = asked.tool.name == ADDS
            && asked.args.get("action").is_some_and(|it| it == "do")
            && (request.foreign || !request.outside.is_empty());
        let why = FACTS["said"]["serious"].as_str().filter(|_| is_serious);
        Ok(Facts {
            serious: why.unwrap_or_default().into(),
            ..Facts::default()
        })
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let done = self.ask(asked, &asked.tool.name);
        let done = done.map_err(|failed| told(&asked.tool.name, failed))?;
        let (Some(text), Some(spoken), Some(is_failed), Some(is_models)) = (
            done["text"].as_str(),
            done["spoken"].as_str(),
            done["is_failed"].as_bool(),
            done["is_models"].as_bool(),
        ) else {
            return Err(lost());
        };
        Ok(Done {
            origin: if is_models { ORIGIN } else { OWN }.into(),
            is_ok: !is_failed,
            spoken: spoken.into(),
            ..Done::of(text)
        })
    }

    fn summary(&self, asked: &Asked<'_>) -> String {
        let usual = || asked.tool.summary(asked.args).unwrap_or_default();
        if asked.tool.name == LISTS {
            return usual();
        }
        let name = format!("{}_summary", asked.tool.name);
        let words = self.ask(asked, &name).ok();
        let words = words.and_then(|words| words["text"].as_str().map(str::to_owned));
        words
            .filter(|words| !words.is_empty())
            .unwrap_or_else(usual)
    }
}

#[cfg(test)]
mod tests {
    use std::os::unix::net::UnixListener;

    use super::*;

    #[test]
    fn a_voice_service_runs_when_its_socket_takes_who_asks() {
        let folder = tempfile::tempdir().unwrap();
        let socket = folder.path().join("control.sock");
        assert!(!has_voice(&socket));
        let service = UnixListener::bind(&socket).unwrap();
        assert!(has_voice(&socket));
        drop(service);
        assert!(!has_voice(&socket));
    }
    #[test]
    fn an_end_that_nobody_saw_is_told_by_what_was_asked() {
        let told = |tool| {
            let told = told(tool, lost());
            (told.how, told.origin)
        };
        assert_eq!(told(ADDS), (How::Uncertain, OWN.into()));
        assert_eq!(told(CANCELS), (How::Uncertain, ORIGIN.into()));
        assert_eq!(told(LISTS), (How::Failed, OWN.into()));
        let refused = Failed::new(How::Failed, "a");
        assert_eq!(super::told(CANCELS, refused).origin, OWN);
    }
}
