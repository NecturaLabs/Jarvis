//! What the groups of the desktop have in common (`pc/rustdesktop.py`): whose request a call comes from,
//! what programs need of the environment, and how the toolbox tells the end of a call.

use std::{env, sync::LazyLock, time::Duration};

use jarvis_gate::{OwnerOnly, Request};
use jarvis_program::words::fill;
use jarvis_system::until::Until;
use serde_json::{Map, Value, json};

use super::stats;
use crate::tool::{Answer, Asked, Desk, Failed, GATE, How, Nobody, OWN};

/// The toolbox keeps nothing between two of these calls.
const SESSION: &str = "desktop";
/// The words of programs: their names, and the titles of their windows.
pub const PROCESS: &str = "process";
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
    whose(&asked.moment.request, asked.moment.is_contained)
}

fn whose(request: &Request, is_contained: bool) -> Value {
    json!({
        "foreign": request.foreign,
        "delegated": request.delegated,
        "sandboxed": is_contained,
        "noted": request.noted,
        "scheduled": request.scheduled,
        "overlap": request.overlap,
    })
}

/// Where installed programs and Steam's games are listed.
pub fn folders(desk: &Desk) -> [(&'static str, Value); 2] {
    let steam = json!([
        format!("{}/Steam", desk.place.data_home),
        desk.place.home().join(".steam/steam"),
    ]);
    [("entries", stats::entries(desk).into()), ("steam", steam)]
}

/// What only the user's own request does, or one that they let act for them. `outside` is the text of
/// others that does not matter, where any does.
pub fn owner_only(action: String, outside: Option<Vec<String>>) -> OwnerOnly {
    OwnerOnly {
        action,
        allow_delegated: true,
        allow_scheduled: true,
        allow_overlap: true,
        allowed_outside: outside,
    }
}

/// What a request read of the programs themselves or remembers, which does not matter where the user
/// names what is acted on: they ask now.
pub fn listing_or_remembered() -> Vec<String> {
    let remembered = GATE["origins"]["remembered"].as_array();
    let remembered = remembered.into_iter().flatten().filter_map(Value::as_str);
    remembered.chain([PROCESS]).map(Into::into).collect()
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
    found(looked(asked, name, args, setting, missing)?, OWN)
}

/// The same with the answer as it came, for [`found`].
pub fn looked(
    asked: &Asked<'_>,
    name: &str,
    args: Value,
    setting: Value,
    missing: &str,
) -> Result<Value, Failed> {
    let desk = asked.desk;
    let answer = desk.ask(name, args, setting, within(name), SESSION, Nobody);
    answer.read(missing)
}

/// Has something done, unless the request ended or it cannot begin soon. `whose` words the summary of
/// the call has, for when nobody knows what came of it.
pub fn act(
    asked: &Asked<'_>,
    name: &str,
    args: Value,
    setting: Value,
    missing: &str,
    whose: &str,
) -> Result<Value, Failed> {
    found(acted(asked, name, args, setting, missing, whose)?, whose)
}

/// The same with the answer as it came, for [`found`].
pub fn acted(
    asked: &Asked<'_>,
    name: &str,
    args: Value,
    mut setting: Value,
    missing: &str,
    whose: &str,
) -> Result<Value, Failed> {
    if setting["until"].is_null() {
        let begin = FACTS["calls"]["begin_s"].as_f64().unwrap_or_default();
        setting["until"] = json!(Until::after(Duration::from_secs_f64(begin)));
    }
    let answer = asked
        .desk
        .ask(name, args, setting, within(name), SESSION, Nobody);
    told(answer, missing, whose)
}

/// What the toolbox said of something that was to be done.
fn told(answer: Answer, missing: &str, whose: &str) -> Result<Value, Failed> {
    answer.done(lost()).map_err(|failed| match failed.how {
        How::Uncertain => failed.said_by(whose, ""),
        _ => Failed::new(How::Failed, missing),
    })
}

/// Said when nobody knows whether something was done.
pub fn lost() -> &'static str {
    FACTS["calls"]["lost"].as_str().unwrap_or_default()
}

/// What came of a call, or why it did not do it. `whose` words its summary has.
pub fn found(mut said: Value, whose: &str) -> Result<Value, Failed> {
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
        PROCESS
    } else {
        OWN
    };
    Err(Failed::new(how, text("text")).said_by(origin, text("note")))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_toolbox_is_told_whose_request_it_is() {
        let usual = json!({
            "foreign": false, "delegated": false, "sandboxed": false,
            "noted": "", "scheduled": false, "overlap": false,
        });
        let is = |request: Request, name: &str| {
            let mut expected = usual.clone();
            expected[name] = true.into();
            assert_eq!(whose(&request, false), expected, "{name}");
        };
        let no = Request::default;
        assert_eq!(whose(&no(), false), usual);
        assert_eq!(whose(&no(), true)["sandboxed"], true);
        #[rustfmt::skip]
        let () = {
            is(Request { foreign: true, ..no() }, "foreign");
            is(Request { delegated: true, ..no() }, "delegated");
            is(Request { scheduled: true, ..no() }, "scheduled");
            is(Request { overlap: true, ..no() }, "overlap");
        };
        let closed = Request {
            noted: "closed".into(),
            ..no()
        };
        assert_eq!(whose(&closed, false)["noted"], "closed");
    }

    #[test]
    fn why_a_call_failed_is_a_programs_word_only_where_it_is() {
        let why = |kind: &str, outside: bool| {
            let failed = json!({"kind": kind, "text": "a", "note": "b", "outside": outside});
            let failed = found(json!({"failed": failed}), "process").unwrap_err();
            (failed.how, failed.origin)
        };
        assert_eq!(why("operation", true), (How::Failed, "process".into()));
        assert_eq!(why("refused", false), (How::Refused, "tool_status".into()));
        assert_eq!(why("stopped", false).0, How::Stopped);
        assert_eq!(why("uncertain", false), (How::Uncertain, "process".into()));
    }

    /// What a call was to do may hold a title, whose words are nobody's order.
    #[test]
    fn who_words_a_call_is_known_when_what_came_of_it_is_not() {
        let hung = told(Answer::Unknown, "", PROCESS).unwrap_err();
        let unsure = json!({"failed": {"kind": "uncertain", "text": "It may be closed."}});
        let unsure = found(unsure, PROCESS).unwrap_err();
        for failed in [hung, unsure] {
            assert_eq!((failed.how, &*failed.origin), (How::Uncertain, PROCESS));
        }
        // What was not even begun has no such words.
        let not = told(Answer::NotTaken, "No.", PROCESS).unwrap_err();
        assert_eq!(
            (not.how, &*not.why, &*not.origin),
            (How::Failed, "No.", OWN)
        );
    }
}
