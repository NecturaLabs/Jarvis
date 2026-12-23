//! `pc_volume`, `pc_media` and `pc_power` with small scripts in the place of `wpctl`, `playerctl` and
//! systemd, as Python answers the shared cases too. Every command is compared, and none leaves the test.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

mod common;

use std::{
    collections::BTreeMap,
    fs,
    process::Command,
    sync::Mutex,
    thread,
    time::{Duration, Instant},
};

use common::{Root, cases, later};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
struct Cases {
    controls: Vec<Case>,
}

#[derive(Clone, Deserialize)]
struct Case {
    tool: String,
    args: Value,
    caller: Value,
    /// Whether the PC has a program to log out with.
    uwsm: bool,
    /// The exit status, output and errors of each program that is run, one after the other.
    answers: Vec<(i32, String, String)>,
    checked: Value,
    done: Value,
    ran: Vec<Vec<String>>,
}

/// Keeps what it was called with, and answers from a file for each turn. It runs no other program.
const SCRIPT: &str = r#"#!/bin/sh
folder=${0%/*}
read -r turn < "$folder/turn"
echo $((turn + 1)) > "$folder/turn"
printf '%s\n' "${0##*/}" "$@" "" >> "$folder/told"
[ -e "$folder/answer.$turn" ] || turn=last
. "$folder/answer.$turn"
"#;

/// A PC whose programs give these answers, the last one from then on.
struct Pc(Root);

impl Pc {
    fn new(answers: &[String], programs: &[&str]) -> Self {
        let mut files = BTreeMap::from([
            ("turn".to_owned(), "0\n".to_owned()),
            ("told".to_owned(), String::new()),
            ("script".to_owned(), SCRIPT.to_owned()),
        ]);
        let last = answers.last().cloned().unwrap_or_default();
        files.insert("answer.last".to_owned(), last);
        for (turn, answer) in answers.iter().enumerate() {
            files.insert(format!("answer.{turn}"), answer.clone());
        }
        let root = Root::new(&files);
        // Written by another program: one that this test has open for writing could not be started.
        for program in programs {
            let mut install = Command::new("/usr/bin/install");
            let made = install.args(["-m", "755"]).arg(root.0.join("script"));
            assert!(made.arg(root.0.join(program)).status().unwrap().success());
        }
        Self(root)
    }

    fn call(&self, name: &str, args: &Value, caller: &Value, is_stopped: bool) -> Value {
        let setting = self.setting(caller);
        jarvis_tools_desktop::call(name, args.clone(), setting, &|| is_stopped).unwrap()
    }

    fn setting(&self, caller: &Value) -> Value {
        let folder = &self.0.0;
        json!({"environment": {"PATH": folder}, "programs": folder, "caller": caller, "until": later(60.0)})
    }

    fn told(&self) -> Vec<Vec<String>> {
        let folder = self.0.0.to_str().unwrap().to_owned() + "/";
        let told = fs::read_to_string(self.0.0.join("told")).unwrap();
        let mut each: Vec<Vec<String>> = vec![Vec::new()];
        for line in told.replace(&folder, "").lines() {
            if line.is_empty() {
                each.push(Vec::new());
            } else {
                each.last_mut().unwrap().push(line.to_owned());
            }
        }
        each.pop();
        each
    }
}

const SOUND: [&str; 2] = ["wpctl", "playerctl"];
const POWER: [&str; 3] = ["systemd-run", "systemctl", "uwsm"];

fn answer((status, output, errors): &(i32, String, String)) -> String {
    let quoted = |text: &str| format!("'{}'", text.replace('\'', r"'\''"));
    format!(
        "printf %s {}\nprintf %s {} >&2\nexit {status}\n",
        quoted(output),
        quoted(errors)
    )
}

fn says(output: &str) -> String {
    answer(&(0, output.to_owned(), String::new()))
}

/// What a case has of an answer.
fn plain(mut said: Value, wanted: &Value) -> Value {
    if let Some(failed) = said.get_mut("failed").and_then(Value::as_object_mut) {
        failed.remove("open");
    }
    if let (Some(done), Some(wanted)) = (said.get_mut("done"), wanted["done"].as_object()) {
        // What a tool does not say is as Python has it for all.
        let text = done["text"].clone();
        for (name, usual) in [
            ("spoken", text),
            ("ok", json!(true)),
            ("acted", json!(false)),
            ("outside", json!(false)),
        ] {
            if wanted.contains_key(name) && done.get(name).is_none() {
                done[name] = if name == "spoken" && wanted[name] == "" {
                    json!("")
                } else {
                    usual
                };
            }
        }
    }
    said
}

fn as_said(case: &Case) -> Result<(), String> {
    let programs: Vec<_> = [&SOUND[..], &POWER[..]].concat();
    let programs: Vec<_> = programs
        .into_iter()
        .filter(|name| *name != "uwsm" || case.uwsm)
        .collect();
    let answers: Vec<_> = case.answers.iter().map(answer).collect();
    let pc = Pc::new(&answers, &programs);
    let mut args = case.args.clone();
    let is_step = args.get("delta").is_some();
    let is_looked_at = match &*case.tool {
        "pc_volume" => is_step,
        "pc_media" => args["action"] != "status",
        _ => true,
    };
    let wrong = |said: &Value, wanted: &Value| {
        Err(format!(
            "{said}\n{wanted}\n{} {} {:?}",
            case.tool, case.args, case.answers
        ))
    };
    if is_looked_at {
        let name = case.tool.replace("pc_", "check_");
        let checked = plain(pc.call(&name, &args, &case.caller, false), &Value::Null);
        if checked != case.checked {
            return wrong(&checked, &case.checked);
        }
        if checked["done"].is_null() {
            return if pc.told() == case.ran {
                Ok(())
            } else {
                wrong(&json!(pc.told()), &json!(case.ran))
            };
        }
        if is_step {
            args = json!({"target": checked["done"]["target"]});
        } else if let Some(players) = checked["done"].get("players") {
            args["players"] = players.clone();
        }
    }
    let done = plain(pc.call(&case.tool, &args, &case.caller, false), &case.done);
    if done != case.done {
        return wrong(&done, &case.done);
    }
    if pc.told() != case.ran {
        return wrong(&json!(pc.told()), &json!(case.ran));
    }
    Ok(())
}

#[test]
fn volume_players_and_power_are_changed_as_the_cases_say() {
    let left = Mutex::new(cases::<Cases>().controls);
    let wrong = Mutex::new(Vec::new());
    thread::scope(|scope| {
        for _ in 0..8 {
            scope.spawn(|| {
                loop {
                    let Some(case) = left.lock().unwrap().pop() else {
                        return;
                    };
                    if let Err(why) = as_said(&case) {
                        wrong.lock().unwrap().push(why);
                    }
                }
            });
        }
    });
    let wrong = wrong.into_inner().unwrap();
    assert!(
        wrong.is_empty(),
        "{} differ, first:\n{}",
        wrong.len(),
        wrong[0]
    );
}

fn user() -> Value {
    json!({"foreign": false, "delegated": false, "sandboxed": false, "noted": "", "scheduled": false, "overlap": false})
}

/// Each change with the one command that it sends.
fn changes() -> [(&'static str, Value); 5] {
    [
        ("pc_volume", json!({"percent": 40})),
        ("pc_volume", json!({"mute": true})),
        ("pc_media", json!({"action": "next", "players": ["vlc"]})),
        ("pc_power", json!({"action": "restart"})),
        ("pc_power", json!({"action": "cancel"})),
    ]
}

#[test]
fn what_is_too_late_or_not_wanted_any_more_is_not_done() {
    for (name, args) in changes() {
        for (until, is_stopped, kind) in [
            (Some(-1.0), false, "operation"),
            (None, false, "operation"),
            (Some(60.0), true, "stopped"),
        ] {
            let pc = Pc::new(&[says("")], &[&SOUND[..], &POWER[..]].concat());
            let mut setting = pc.setting(&user());
            setting["until"] = json!(until.map_or(0.0, later));
            if until.is_none() {
                setting.as_object_mut().unwrap().remove("until");
            }
            let said = jarvis_tools_desktop::call(name, args.clone(), setting, &|| is_stopped);
            assert_eq!(said.unwrap()["failed"]["kind"], kind, "{name} {args}");
            assert!(pc.told().is_empty(), "{name} {args}");
        }
    }
}

/// Nothing is changed by a question, so nobody waits for one that hangs once the request ended.
#[test]
fn a_question_ends_with_the_request() {
    let hangs = "exec /usr/bin/sleep 60\n".to_owned();
    let players = says("a\nb\nc\nd\n");
    for (name, args, answers) in [
        ("check_volume", json!({"delta": 5}), vec![hangs.clone()]),
        ("pc_volume", json!({}), vec![hangs.clone()]),
        (
            "check_media",
            json!({"action": "pause"}),
            vec![hangs.clone()],
        ),
        (
            "check_media",
            json!({"action": "pause"}),
            vec![players.clone(), hangs.clone()],
        ),
        (
            "pc_media",
            json!({"action": "status"}),
            vec![players.clone(), hangs.clone()],
        ),
    ] {
        let pc = Pc::new(&answers, &SOUND);
        let start = Instant::now();
        let is_stopped = || pc.told().len() == answers.len();
        let said = jarvis_tools_desktop::call(name, args, pc.setting(&user()), &is_stopped);
        assert_eq!(said.unwrap()["failed"]["kind"], "stopped", "{name}");
        assert!(start.elapsed() < Duration::from_secs(4), "{name}");
        assert_eq!(pc.told().len(), answers.len(), "{name}");
    }
}

/// The players that were told before are named, and no other is told.
#[test]
fn no_player_is_told_once_the_request_ended() {
    let pc = Pc::new(&[says("")], &SOUND);
    let args = json!({"action": "pause", "everything": true, "players": ["a", "b.1", "b.2"]});
    let is_stopped = || !pc.told().is_empty();
    let said = jarvis_tools_desktop::call("pc_media", args, pc.setting(&user()), &is_stopped);
    assert_eq!(
        said.unwrap()["done"],
        json!({"text": "Failed in part. Asked a to pause. Then the request ended. Not told: b.", "outside": true, "acted": true, "ok": false})
    );
    assert_eq!(pc.told(), [["playerctl", "-p", "a", "pause"]]);
}

/// Nothing asks the user before the power is changed, so it must be what they said just now.
#[test]
fn only_the_users_own_words_change_the_power() {
    let who = |name: &str, value: Value| {
        let mut caller = user();
        caller[name] = value;
        caller
    };
    let mut heard = who("foreign", json!(true));
    heard["delegated"] = json!(true);
    let mut unsaid = user();
    unsaid.as_object_mut().unwrap().remove("overlap");
    for (caller, may_change, may_cancel) in [
        (user(), true, true),
        (who("overlap", json!(true)), false, true),
        (unsaid, false, true),
        (who("scheduled", json!(true)), false, false),
        (who("noted", json!("closed")), false, false),
        (heard, false, false),
        (Value::Null, false, false),
    ] {
        for (action, may) in [("shut_down", may_change), ("cancel", may_cancel)] {
            for name in ["check_power", "pc_power"] {
                let pc = Pc::new(&[says("")], &POWER);
                let said = pc.call(name, &json!({"action": action}), &caller, false);
                assert_eq!(
                    said["failed"]["kind"] == "refused",
                    !may,
                    "{name} {action} {caller}"
                );
                assert_eq!(
                    pc.told().is_empty(),
                    !may || name == "check_power",
                    "{caller}"
                );
            }
        }
    }
}

/// The user's own systemd is never asked for a call that does not say where its programs are.
#[test]
fn power_is_not_changed_when_it_is_not_said_by_what() {
    let mut setting = Pc::new(&[], &[]).setting(&user());
    setting.as_object_mut().unwrap().remove("programs");
    let args = json!({"action": "cancel"});
    assert_eq!(common::call("pc_power", args, setting), None);
}

#[test]
fn the_programs_that_change_the_power_are_those_of_the_setting() {
    let pc = Pc::new(&[says("")], &POWER);
    let mut setting = pc.setting(&user());
    setting["environment"]["PATH"] = json!("/nonexistent");
    let said = common::call("pc_power", json!({"action": "cancel"}), setting).unwrap();
    assert_eq!(said["done"]["ok"], true, "{said}");
    assert_eq!(pc.told().len(), 3);
}

/// A command may have been done though nobody said so. What was only asked is not known.
#[test]
fn a_command_without_an_answer_may_have_been_done() {
    let hangs = "exec /usr/bin/sleep 60\n".to_owned();
    let start = Instant::now();
    let playing = [says("vlc\n"), says("Playing\n"), hangs.clone()];
    thread::scope(|scope| {
        for (name, args, answers, kind) in [
            (
                "pc_volume",
                json!({"percent": 40}),
                vec![hangs.clone()],
                "uncertain",
            ),
            (
                "pc_volume",
                json!({"mute": true}),
                vec![hangs.clone()],
                "uncertain",
            ),
            ("pc_volume", json!({}), vec![hangs.clone()], "operation"),
            (
                "pc_media",
                json!({"action": "status"}),
                vec![hangs.clone()],
                "operation",
            ),
            (
                "pc_media",
                json!({"action": "next"}),
                playing.to_vec(),
                "uncertain",
            ),
            (
                "pc_media",
                json!({"action": "pause"}),
                playing.to_vec(),
                "operation",
            ),
            (
                "pc_power",
                json!({"action": "restart"}),
                vec![hangs.clone()],
                "uncertain",
            ),
            (
                "pc_power",
                json!({"action": "cancel"}),
                vec![hangs.clone()],
                "uncertain",
            ),
        ] {
            scope.spawn(move || {
                let pc = Pc::new(&answers, &[&SOUND[..], &POWER[..]].concat());
                let said = pc.call(name, &args, &user(), false);
                assert_eq!(said["failed"]["kind"], kind, "{name} {args} {said}");
                assert_eq!(pc.told().len(), answers.len(), "{name} {args}");
            });
        }
    });
    assert!(start.elapsed() < Duration::from_secs(40));
}

#[test]
fn a_program_that_is_not_there_changes_nothing() {
    for (name, args) in changes() {
        let pc = Pc::new(&[], &[]);
        let said = pc.call(name, &args, &user(), false);
        assert_eq!(said["failed"]["kind"], "operation", "{name} {said}");
    }
}
