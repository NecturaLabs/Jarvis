//! Programs of the user: one is opened where they say, those that run are listed, and one of a list is
//! stopped (`pc/rustdesktop.py`, `pc/rustprocesses.py`).
//!
//! A process is stopped only by the number that this request was shown for the name the user said, and
//! only while it is still that process. A request heard in PC audio stops only what such a one opened.

use std::{sync::Arc, time::Duration};

use jarvis_gate::{Args, OwnerOnly};
use jarvis_program::words::line;
use jarvis_system::until::Until;
use serde_json::{Value, json};

use super::{
    desktop,
    listed::{self, FACTS, Listed, say},
    spawned, stats,
};
use crate::tool::{Answer, Asked, Done, Failed, GATE, Group, How, Nobody, OWN, prefix};

const OPENS: &str = "open_app";
const FINDS: &str = "find_processes";
const STOPS: &str = "stop_process";
/// The toolbox keeps nothing between two calls for processes.
const SESSION: &str = "processes";
/// For one that hangs: a list of all measures for half a second.
const WITHIN: Duration = Duration::from_secs(10);
/// The names of programs, and the titles of their windows.
const ORIGIN: &str = "process";

pub struct Apps {
    listed: Arc<Listed>,
}

fn text<'a>(value: &'a Value, name: &str) -> &'a str {
    value[name].as_str().unwrap_or_default()
}

fn owner_only(action: String, allowed_outside: Option<Vec<String>>) -> OwnerOnly {
    OwnerOnly {
        action,
        allow_delegated: true,
        allow_scheduled: true,
        allow_overlap: true,
        allowed_outside,
    }
}

/// What the toolbox must know to open a program.
fn setting(asked: &Asked<'_>) -> Value {
    let (desk, apps) = (asked.desk, &asked.desk.values["apps"]);
    json!({
        "caller": desktop::caller(asked),
        "socket": stats::hyprland(),
        "apps": apps["programs"],
        "installed": apps["installed"],
        "words": asked.moment.request.owner(),
        "entries": stats::entries(desk),
        "steam": [
            format!("{}/Steam", desk.place.data_home),
            desk.place.home().join(".steam/steam"),
        ],
    })
}

fn may_open(asked: &Asked<'_>) -> Result<(), Failed> {
    let action = desktop::say("open", "action", &[]);
    asked.moment.allows(&owner_only(action, None))
}

/// Where it was not even looked for the program.
fn not_opened(asked: &Asked<'_>) -> String {
    let name = asked.args.get("app").and_then(Value::as_str);
    desktop::say("open", "not_taken", &[("name", name.unwrap_or_default())])
}

fn open(asked: &Asked<'_>) -> Result<Done, Failed> {
    may_open(asked)?;
    let args = json!(asked.args);
    let done = desktop::act(asked, OPENS, args, setting(asked), &not_opened(asked), OWN)?;
    for window in of_others(&done, asked.moment.request.foreign) {
        let started = spawned::process_of(window).and_then(|pid| started(asked, pid).ok()?);
        let since = done["since"].as_u64().unwrap_or(u64::MAX);
        spawned::add(window.clone(), started, since);
    }
    Ok(opened(&done))
}

/// What came of opening a program, whose own words may be in it.
fn opened(done: &Value) -> Done {
    let is_ok = done["ok"] == true;
    let origin = if done["outside"] == true { ORIGIN } else { OWN };
    Done {
        origin: origin.into(),
        is_ok,
        spoken: text(done, "spoken").into(),
        note: text(done, "note").into(),
        has_acted: !is_ok,
        ..Done::of(text(done, "text"))
    }
}

/// The windows that somebody heard in PC audio had opened. What the user had opened stays theirs alone.
fn of_others(done: &Value, is_foreign: bool) -> &[Value] {
    let opened = done["opened"].as_array().filter(|_| is_foreign);
    opened.map_or(&[], Vec::as_slice)
}

fn ask(asked: &Asked<'_>, name: &str, args: Value, within: Duration) -> Answer {
    let setting = stats::place(asked.desk);
    asked.desk.ask(name, args, setting, within, SESSION, Nobody)
}

/// When the process with this number started, or nothing when there is none.
fn started(asked: &Asked<'_>, pid: u64) -> Result<Option<u64>, Failed> {
    let said = ask(asked, "watch_target", json!({"pid": pid}), WITHIN).read("")?;
    // Without an answer it may still be there.
    if !said["done"].is_object() {
        return Err(Failed::new(How::Failed, ""));
    }
    Ok(said["done"]["process"]["started"].as_u64())
}

/// Why the toolbox did not stop a process.
fn not_stopped(failed: &Value) -> Failed {
    let how = if text(failed, "kind") == "refused" {
        How::Refused
    } else {
        How::Failed
    };
    Failed::new(how, text(failed, "text")).said_by(text(failed, "origin"), text(failed, "note"))
}

/// Only the user's own request stops a program, or one that they let act for them. What it read of the
/// programs themselves does not matter, nor what it remembers: the user asks now.
fn may_stop(asked: &Asked<'_>) -> Result<(), Failed> {
    let remembered = GATE["origins"]["remembered"].as_array();
    let remembered = remembered.into_iter().flatten().filter_map(Value::as_str);
    let allowed = remembered.chain([ORIGIN]).map(Into::into).collect();
    let rule = owner_only(say("action", &[]), Some(allowed));
    asked.moment.allows(&rule)
}

/// The process as it was bound, with what decides whether its windows may close.
fn bound(is_foreign: bool, args: &Args) -> Value {
    json!({
        "pid": args.get("pid"),
        "program": args.get("program"),
        "started": args.get("started"),
        "foreign": is_foreign,
        "opened": if is_foreign { spawned::windows() } else { Vec::new() },
    })
}

impl Apps {
    pub fn new(listed: Arc<Listed>) -> Self {
        Self { listed }
    }

    fn find(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let said = ask(asked, FINDS, json!(asked.args), WITHIN);
        let said = said.read(&listed::say("unlistable", &[]))?;
        if said["failed"].is_object() {
            let step = desktop::say("open", "ask_which", &[]);
            let not = line(prefix(1), text(&said["failed"], "text"), &step);
            return Ok(Done::not(not, ""));
        }
        let done = &said["done"];
        if asked.args.contains_key("name") {
            self.listed.add(asked, &done["shown"]);
        }
        Ok(Done {
            origin: ORIGIN.into(),
            note: text(done, "note").into(),
            ..Done::of(text(done, "text"))
        })
    }

    /// Binds a number to the process that this request was shown for it.
    fn bind(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        may_stop(asked)?;
        let mut args = asked.args.clone();
        let pid = args.get("pid").and_then(Value::as_u64).unwrap_or_default();
        let shown = self.listed.get(asked.moment, pid, "stop")?;
        // A number that a program of theirs had may be of one of the user's now.
        let is_foreign = asked.moment.request.foreign;
        if is_foreign && !spawned::has_process(pid, shown.started) {
            return Err(Failed::new(How::Refused, say("not_heards", &[])));
        }
        args.insert("program".into(), shown.program.into());
        args.insert("started".into(), shown.started.into());
        args.insert("window".into(), shown.title.into());
        let said = ask(asked, "check_process", bound(is_foreign, &args), WITHIN);
        let said = said.read(&say("no_windows", &[]))?;
        if said["failed"].is_object() {
            return Err(not_stopped(&said["failed"]));
        }
        Ok(args)
    }

    fn stop(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        may_stop(asked)?;
        let (args, program) = (asked.args, asked.args.get("program"));
        let program = program.and_then(Value::as_str).unwrap_or_default();
        let number = |name: &str| args.get(name).and_then(Value::as_u64).unwrap_or_default();
        self.listed.get(asked.moment, number("pid"), "stop")?;
        let mut told = bound(asked.moment.request.foreign, args);
        told["force"] = json!(args.get("force") == Some(&true.into()));
        // It is told nothing later than that, long before nobody waits for it any more.
        told["until"] = json!(Until::after(WITHIN / 2));
        let seconds = FACTS["limits"]["stop_wait_s"].as_f64().unwrap_or_default();
        let within = WITHIN + Duration::from_secs_f64(seconds);
        let done = |text| Done {
            origin: ORIGIN.into(),
            ..Done::of(text)
        };
        let ended = || done(say("ended", &[("program", program)]));
        let said = match ask(asked, STOPS, told, within) {
            Answer::Said(said) => said,
            Answer::NotTaken => return Err(Failed::new(How::Failed, say("no_windows", &[]))),
            // What was told to stop once is not told again.
            Answer::Unknown => {
                let started = started(asked, number("pid"));
                if started.is_ok_and(|started| started != Some(number("started"))) {
                    return Ok(ended());
                }
                let why = say("uncertain", &[("program", program)]);
                return Ok(Done {
                    is_ok: false,
                    is_uncertain: true,
                    ..done(line(prefix(3), &why, ""))
                });
            }
        };
        if said["failed"].is_object() {
            return Err(not_stopped(&said["failed"]));
        }
        if said["done"]["ended"] == true {
            return Ok(ended());
        }
        let with = [("program", program), ("seconds", &*seconds.to_string())];
        Ok(Done {
            is_ok: false,
            has_acted: true,
            note: say("force", &[]),
            ..done(line(prefix(1), &say("goes_on", &with), ""))
        })
    }
}

impl Group for Apps {
    fn has(&self, tool: &str) -> bool {
        [OPENS, FINDS, STOPS].contains(&tool)
    }

    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        match &*asked.tool.name {
            OPENS => {
                may_open(asked)?;
                let args = json!(asked.args);
                let missing = not_opened(asked);
                let found = desktop::look(asked, "check_app", args, setting(asked), &missing)?;
                let nudge = &found["nudge"];
                if nudge.is_object() && asked.moment.refuses_once("open_app:steam") {
                    let nudged = Failed::new(How::Nudged, text(nudge, "text"));
                    return Err(nudged.said_by(OWN, text(nudge, "note")));
                }
                Ok(asked.args.clone())
            }
            STOPS => self.bind(asked),
            _ => Ok(asked.args.clone()),
        }
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        match &*asked.tool.name {
            OPENS => open(asked),
            STOPS => self.stop(asked),
            _ => self.find(asked),
        }
    }

    fn summary(&self, asked: &Asked<'_>) -> String {
        let text = |name: &str| asked.args.get(name).and_then(Value::as_str);
        match &*asked.tool.name {
            OPENS => {
                let place = match text("where").unwrap_or(desktop::default_workspace()) {
                    "background" => desktop::say("place", "background", &[]),
                    place => desktop::say("place", "workspace", &[("workspace", place)]),
                };
                let name = text("app").unwrap_or_default();
                desktop::say("open", "summary", &[("name", name), ("place", &place)])
            }
            STOPS => {
                let is_forced = asked.args.get("force") == Some(&true.into());
                let unnamed = say("unnamed", &[]);
                let program = [("program", text("program").unwrap_or(&unnamed))];
                let what = if is_forced {
                    "summary_forced"
                } else {
                    "summary"
                };
                let what = say(what, &program);
                match text("window").filter(|title| !title.is_empty()) {
                    Some(title) => say("summary_windows", &[("asked", &what), ("window", title)]),
                    None => what,
                }
            }
            _ => asked.tool.summary(asked.args).unwrap_or_default(),
        }
    }

    fn delivered(&self, asked: &Asked<'_>, read: &str) {
        if asked.tool.name == FINDS {
            self.listed.was_read(asked, read);
        }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use jarvis_gate::Args;

    use super::{bound, of_others, opened};

    #[test]
    fn the_toolbox_is_told_for_whom_a_program_is_stopped() {
        assert_eq!(bound(true, &Args::new())["foreign"], true);
        assert_eq!(bound(false, &Args::new())["foreign"], false);
        assert_eq!(bound(false, &Args::new())["opened"], json!([]));
    }

    #[test]
    fn what_a_program_says_of_itself_is_not_jarviss_word() {
        let said = |outside| opened(&json!({"text": "a", "ok": true, "outside": outside}));
        assert_eq!(said(true).origin, "process");
        assert_eq!(said(false).origin, "tool_status");
        assert!(opened(&json!({"ok": false})).has_acted);
    }

    #[test]
    fn what_the_user_had_opened_is_never_anothers_to_close() {
        let done = json!({"opened": [["0x1", "1a", "kitty", 7]], "since": 3});
        assert!(of_others(&done, false).is_empty());
        assert_eq!(of_others(&done, true).len(), 1);
    }
}
