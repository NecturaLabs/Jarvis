//! What only Python can tell: `jarvis_host/doctorfacts.py` is asked for exactly that.

use std::{io, path::Path, time::Duration};

use jarvis_services::{Role, trouble};
use jarvis_system::ran::Ran;
use serde_json::{Map, Value, json};

use crate::doctor::{
    Known, Wants,
    server::STARTS,
    sound::{text, wake},
    words::{Check, Part, say},
};

/// Loading the wake word models reads some hundred megabytes of Python's packages.
const MOST: Duration = Duration::from_secs(30);

/// What came of it, for each place in the answer.
#[derive(Default)]
pub struct Told {
    pub wake: Part,
    /// The check of a model server on another computer, or for others.
    pub server: Part,
    pub plugins: Part,
}

/// How long Python may take for everything.
pub fn most(wants: Wants) -> Duration {
    if wants.wait { MOST + STARTS } else { MOST }
}

/// Asks Python. It is asked in any case, for the services are Python, too, and a doctor should tell
/// when it does not run.
pub fn ask(known: &Known, wants: Wants) -> Told {
    let role = known.strata.mode;
    let here = role != Role::Backend;
    let (mut told, files) = match here {
        true => {
            let (wake, files) = wake(known);
            let told = Told {
                wake,
                ..Told::default()
            };
            (told, files)
        }
        false => (Told::default(), Vec::new()),
    };
    let enabled = known.values["plugins"]["enabled"].as_array();
    let has_plugins = here && !wants.quick && enabled.is_some_and(|all| !all.is_empty());
    let asks_server = role != Role::Local && !wants.no_service;
    let mut asked = Map::new();
    let mut what = Vec::new();
    let mut ask = |name: &str, value: Value| {
        asked.insert(name.to_owned(), value);
        what.push(say(&format!("python_{name}"), &[]));
    };
    if !files.is_empty() {
        ask("wake", json!(files));
    }
    if has_plugins {
        ask("plugins", true.into());
    }
    if asks_server {
        ask("server", how(wants));
    }
    match answer(known, &Value::Object(asked), most(wants)) {
        Err(why) => {
            let unknown = match what.is_empty() {
                true => String::new(),
                false => say("python_unknown", &[("what", &what.join(", "))]),
            };
            let checkout = known.checkout.display().to_string();
            let about = [
                ("why", &*why),
                ("unknown", &unknown),
                ("checkout", &checkout),
            ];
            let check = Check::of(false, "python_silent", "python_fix", &about);
            told.wake.check(check);
        }
        Ok(answers) => {
            let broken = answers["wake"].as_object();
            for file in &files {
                let Some(why) = broken.and_then(|broken| broken.get(file)) else {
                    continue;
                };
                let name = Path::new(file).file_stem().unwrap_or_default();
                let about = [("name", &*name.to_string_lossy()), ("why", text(why))];
                let check = Check::of(false, "wake_broken", "wake_broken_fix", &about);
                told.wake.check(check);
            }
            let notes = answers["plugins"].as_array().into_iter().flatten();
            told.plugins.notes = notes.map(|note| text(note).to_owned()).collect();
            if let Some([ok, what, fix]) = answers["server"].as_array().map(Vec::as_slice) {
                let (what, fix) = (text(what).to_owned(), text(fix).to_owned());
                told.server.check(Check::new(*ok == true, what, fix));
            }
        }
    }
    told
}

/// How a server is asked for.
fn how(wants: Wants) -> Value {
    match wants.wait {
        true => "wait".into(),
        false => true.into(),
    }
}

/// Python did not answer.
pub struct Silent;

/// The state of the model server here, for one that this program cannot ask.
pub fn state(known: &Known, wants: Wants) -> Result<Option<String>, Silent> {
    let told = answer(known, &json!({"state": how(wants)}), most(wants)).map_err(|_| Silent)?;
    Ok(told["state"].as_str().map(str::to_owned))
}

/// Python's answer, or why there is none.
fn answer(known: &Known, asked: &Value, most: Duration) -> Result<Value, String> {
    let mut command = known.program(&known.place.python);
    command.args(["-P", "-m", "jarvis_host.doctorfacts"]);
    let ran = Ran::of(command.arg(asked.to_string()), most).map_err(|why| {
        if why.kind() == io::ErrorKind::TimedOut {
            return say("python_slow", &[("seconds", &most.as_secs().to_string())]);
        }
        trouble(&why, &known.place.python)
    })?;
    let read = serde_json::from_slice(&ran.out).ok();
    let read = read.filter(|answer: &Value| ran.succeeded() && answer.is_object());
    // The last line of a fault says what it is.
    let said = String::from_utf8_lossy(&ran.err);
    let last = said.lines().rfind(|line| !line.trim().is_empty());
    read.ok_or_else(|| last.unwrap_or("?").trim().chars().take(200).collect())
}
