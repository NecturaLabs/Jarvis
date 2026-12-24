//! What only Python can tell: `jarvis_host/doctorfacts.py` is asked for exactly that.

use std::{io, path::Path, time::Duration};

use jarvis_services::{Role, trouble};
use jarvis_system::ran::Ran;
use serde_json::{Value, json};

use crate::doctor::{
    Known,
    sound::{text, wake},
    words::{Check, Part, say},
};

/// Loading the wake word models reads some hundred megabytes of Python's packages.
pub const MOST: Duration = Duration::from_secs(30);

/// What came of it, for each place in the answer.
#[derive(Default)]
pub struct Told {
    pub wake: Part,
}

/// Asks Python. It is asked in any case, for the services are Python, too, and a doctor should tell
/// when it does not run.
pub fn ask(known: &Known) -> Told {
    let (wake, files) = match known.strata.mode {
        Role::Backend => Default::default(),
        Role::Local | Role::Remote => wake(known),
    };
    let mut told = Told { wake };
    let asked = match files.is_empty() {
        true => json!({}),
        false => json!({"wake": files}),
    };
    match answer(known, &asked) {
        Err(why) => {
            let unknown = match files.is_empty() {
                true => String::new(),
                false => say("python_unknown", &[("what", &say("python_wake", &[]))]),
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
        }
    }
    told
}

/// Python's answer, or why there is none.
fn answer(known: &Known, asked: &Value) -> Result<Value, String> {
    let mut command = known.program(&known.place.python);
    command.args(["-P", "-m", "jarvis_host.doctorfacts"]);
    let ran = Ran::of(command.arg(asked.to_string()), MOST).map_err(|why| {
        if why.kind() == io::ErrorKind::TimedOut {
            return say("python_slow", &[("seconds", &MOST.as_secs().to_string())]);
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
