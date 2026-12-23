//! What the groups of the desktop have in common (`pc/rustdesktop.py`): whose request a call comes from,
//! what programs need of the environment, and how the toolbox tells the end of a call.

use std::{env, sync::LazyLock, time::Duration};

use jarvis_program::words::fill;
use jarvis_system::until::Until;
use serde_json::{Map, Value, json};

use crate::tool::{Asked, Failed, How, Nobody, OWN};

/// The toolbox keeps nothing between two of these calls.
const SESSION: &str = "desktop";
/// What talks to the user's systemd needs to find it.
pub const SESSION_BUS: [&str; 2] = ["XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"];

static FACTS: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/desktop.json")).expect("its facts")
});

/// What is said, by its names in `contracts/desktop.json`.
pub fn say(part: &str, what: &str, with: &[(&str, &str)]) -> String {
    fill(FACTS["said"][part][what].as_str().unwrap_or_default(), with)
}

/// Where a program opens when the user named no place.
pub fn default_workspace() -> &'static str {
    FACTS["default_workspace"].as_str().unwrap_or_default()
}

/// Whose request it is. The toolbox refuses by itself what is not the user's.
pub fn caller(asked: &Asked<'_>) -> Value {
    let (request, moment) = (&asked.moment.request, asked.moment);
    json!({
        "foreign": request.foreign,
        "delegated": request.delegated,
        "sandboxed": moment.is_contained,
        "noted": request.noted,
        "scheduled": request.scheduled,
        "overlap": request.overlap,
    })
}

/// These of this program's variables.
pub fn environment(names: &[&str]) -> Value {
    let given = names
        .iter()
        .filter_map(|name| Some(((*name).to_owned(), env::var(name).ok()?.into())));
    Value::Object(given.collect::<Map<_, _>>())
}

fn within(name: &str) -> Duration {
    let seconds = FACTS["calls"]["within_s"][name].as_f64();
    Duration::try_from_secs_f64(seconds.unwrap_or_default()).unwrap_or_default()
}

/// Asks for what only reads. `missing` is why it failed when there is no answer.
pub fn look(
    asked: &Asked<'_>,
    name: &str,
    args: Value,
    setting: Value,
    missing: &str,
) -> Result<Value, Failed> {
    let desk = asked.desk;
    let answer = desk.ask(name, args, setting, within(name), SESSION, Nobody);
    found(answer.read(missing)?, OWN)
}

/// Has something done, unless the request ended or it cannot begin soon. `whose` words the summary of
/// the call has, for when nobody knows what came of it.
pub fn act(
    asked: &Asked<'_>,
    name: &str,
    args: Value,
    mut setting: Value,
    missing: &str,
    whose: &str,
) -> Result<Value, Failed> {
    let begin = FACTS["calls"]["begin_s"].as_f64().unwrap_or_default();
    setting["until"] = json!(Until::after(Duration::from_secs_f64(begin)));
    let answer = asked
        .desk
        .ask(name, args, setting, within(name), SESSION, Nobody);
    let lost = FACTS["calls"]["lost"].as_str().unwrap_or_default();
    let said = answer.done(lost).map_err(|failed| match failed.how {
        How::Uncertain => failed.said_by(whose, ""),
        _ => Failed::new(How::Failed, missing),
    })?;
    found(said, whose)
}

/// What came of a call, or why it did not do it.
fn found(mut said: Value, whose: &str) -> Result<Value, Failed> {
    let failed = &said["failed"];
    let text = |name: &str| failed[name].as_str().unwrap_or_default();
    let how = match text("kind") {
        "" => return Ok(said["done"].take()),
        "stopped" => How::Stopped,
        "uncertain" => return Err(Failed::new(How::Uncertain, text("text")).said_by(whose, "")),
        "refused" => How::Refused,
        _ => How::Failed,
    };
    // A program's own words are not Jarvis's.
    let origin = if failed["outside"] == true {
        "process"
    } else {
        OWN
    };
    Err(Failed::new(how, text("text")).said_by(origin, text("note")))
}
