//! `pc_window` and `pc_window_close` with a stand-in for Hyprland whose windows change with what it is
//! told, as Python answers the shared cases too. Every command is compared.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

mod common;

use std::{
    collections::{BTreeMap, VecDeque},
    io::{Read as _, Write as _},
    os::unix::net::{UnixListener, UnixStream},
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    thread,
    time::Duration,
};

use common::{Root, call, cases, later};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
struct Cases {
    changes: Vec<Group>,
}

/// Calls on a PC with these programs.
#[derive(Deserialize)]
struct Group {
    files: BTreeMap<String, String>,
    cases: Vec<Case>,
}

#[derive(Clone, Deserialize)]
struct Case {
    named: Value,
    close: bool,
    action: String,
    workspace: Option<String>,
    caller: Value,
    opened: Value,
    /// The windows while it is looked at, and when it is done.
    first: String,
    then: String,
    #[serde(flatten)]
    told: Told,
    checked: Value,
    done: Value,
    ran: Vec<String>,
}

/// What Hyprland answers. `after`: its lists after each command, by turns, the last one from then on.
#[derive(Clone, Deserialize)]
struct Told {
    after: VecDeque<VecDeque<String>>,
    screens: String,
    takes: VecDeque<String>,
}

fn next(turns: &mut VecDeque<String>) -> String {
    let last = turns.len() < 2;
    let answer = if last {
        turns.front().cloned()
    } else {
        turns.pop_front()
    };
    answer.unwrap()
}

fn hyprland(socket: &Path, first: String, mut told: Told) -> Arc<Mutex<Vec<String>>> {
    let listener = UnixListener::bind(socket).unwrap();
    let ran = Arc::new(Mutex::new(Vec::new()));
    let commands = ran.clone();
    let mut lists = VecDeque::from([first]);
    thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let mut asked = vec![0; 1 << 16];
            let size = stream.read(&mut asked).unwrap();
            let answer = match str::from_utf8(&asked[..size]).unwrap() {
                "" => return, // the test is over
                "j/clients" => next(&mut lists),
                "j/monitors" => told.screens.clone(),
                lua => {
                    let lua = lua.strip_prefix("eval ").unwrap();
                    commands.lock().unwrap().push(lua.to_owned());
                    if let Some(after) = told.after.pop_front() {
                        lists = after;
                    }
                    next(&mut told.takes)
                }
            };
            let _ = stream.write_all(answer.as_bytes());
        }
    });
    ran
}

/// Asks once in a desktop of its own, and gives what Hyprland was told too.
fn ask(
    name: &str,
    args: Value,
    setting: &Value,
    first: &str,
    told: Told,
    is_stopped: bool,
) -> (Value, Vec<String>) {
    let folder = Root::new(&BTreeMap::new());
    let socket = folder.0.join("s");
    let ran = hyprland(&socket, first.to_owned(), told);
    let mut setting = setting.clone();
    setting["socket"] = json!(socket);
    let said = jarvis_tools_desktop::call(name, args, setting, &|| is_stopped).unwrap();
    let _ = UnixStream::connect(&socket); // ends the stand-in
    let ran = ran.lock().unwrap().clone();
    (said, ran)
}

/// The answer as the cases have it: every open window beside it, when Python looked at them.
fn plain(mut said: Value, case: &Value) -> Value {
    let what = if said["done"].is_object() {
        "done"
    } else {
        "failed"
    };
    let open = said[what].as_object_mut().unwrap().remove("open").unwrap();
    if let Some(window) = said["done"].get("window").cloned() {
        said["done"].as_object_mut().unwrap().remove("window");
        for name in ["app", "title", "address"] {
            said["done"][name] = window[name].clone();
        }
    }
    said["open"] = if case["open"].is_null() {
        Value::Null
    } else {
        open
    };
    said
}

fn changes_as_said(folders: &[PathBuf], case: &Case) -> Result<(), String> {
    let setting = json!({"caller": case.caller, "opened": case.opened, "outside": false, "entries": folders, "until": later(60.0)});
    let mut args = json!({"named": case.named});
    let (check, act) = if case.close {
        ("check_close", "pc_window_close")
    } else {
        args["action"] = json!(case.action);
        if let Some(workspace) = &case.workspace {
            args["workspace"] = json!(workspace);
        }
        ("check_window", "pc_window")
    };
    let first = |said: &Value, wanted: &Value| {
        let about = json!({"named": case.named, "action": case.action, "workspace": case.workspace, "first": case.first, "then": case.then, "after": case.told.after, "takes": case.told.takes});
        Err(format!("{said}\n{wanted}\n{about:#}"))
    };
    let (checked, ran) = ask(
        check,
        args.clone(),
        &setting,
        &case.first,
        case.told.clone(),
        false,
    );
    let bound = checked["done"]["window"].clone();
    let checked = plain(checked, &case.checked);
    if checked != case.checked || !ran.is_empty() {
        return first(&checked, &case.checked);
    }
    if case.done.is_null() {
        return Ok(());
    }
    args["bound"] = bound;
    let (done, ran) = ask(act, args, &setting, &case.then, case.told.clone(), false);
    let done = plain(done, &case.done);
    if done != case.done {
        return first(&done, &case.done);
    }
    if ran != case.ran {
        return first(&json!(ran), &json!(case.ran));
    }
    Ok(())
}

/// It waits for real, so the cases run beside one another.
#[test]
fn windows_are_changed_as_the_cases_say() {
    let groups = cases::<Cases>().changes;
    let roots: Vec<_> = groups.iter().map(|group| Root::new(&group.files)).collect();
    let folders: Vec<_> = roots
        .iter()
        .map(|root| vec![root.0.join("entries")])
        .collect();
    let each = groups.iter().zip(&folders);
    let left: Vec<_> = each
        .flat_map(|(group, folders)| group.cases.iter().map(move |case| (folders, case)))
        .collect();
    let left = Mutex::new(left);
    let wrong = Mutex::new(Vec::new());
    // Most of a case is waiting, but a busy PC must still answer each socket in time.
    thread::scope(|scope| {
        for _ in 0..24 {
            scope.spawn(|| {
                loop {
                    let Some((folders, case)) = left.lock().unwrap().pop() else {
                        return;
                    };
                    if let Err(why) = changes_as_said(folders, case) {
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

fn window(more: &Value) -> Value {
    let mut window = json!({"address": "0xa1", "stableId": "1a", "mapped": true, "class": "org.omarchy.editor", "title": "Notes", "pid": 7, "workspace": {"address": "1"}, "focusHistoryID": 1});
    for (name, value) in more.as_object().unwrap() {
        window[name] = value.clone();
    }
    window
}

fn listed(windows: &[Value]) -> String {
    json!(windows).to_string()
}

/// Hyprland, which takes all that it is told and shows these windows after each command.
fn takes(after: &[String]) -> Told {
    Told {
        after: after
            .iter()
            .map(|list| VecDeque::from([list.clone()]))
            .collect(),
        screens: r#"[{"id": 0, "name": "DP-1", "x": 0, "y": 0, "width": 80, "height": 60, "scale": 1.0, "activeWorkspace": {"address": "1"}}]"#
            .to_owned(),
        takes: VecDeque::from(["ok".to_owned()]),
    }
}

fn user() -> Value {
    json!({"foreign": false, "delegated": false, "sandboxed": false, "noted": "", "scheduled": false, "overlap": false})
}

fn setting() -> Value {
    json!({"caller": user(), "opened": [], "outside": false, "entries": [], "until": later(60.0)})
}

fn moving(place: &str) -> Value {
    json!({"named": {"program": "editor"}, "action": "move", "workspace": place, "bound": bound()})
}

fn closing() -> Value {
    json!({"named": {"program": "editor"}, "bound": bound()})
}

fn bound() -> Value {
    json!({"address": "0xa1", "stable": "1a", "app": "org.omarchy.editor", "title": "Notes"})
}

/// It is put into what Hyprland runs, so nothing else than a place is, whatever Python let through.
#[test]
fn a_place_that_is_none_is_refused_before_anything_is_read() {
    let wrong = [
        "1, follow = true",
        "1 }) os.exit() --",
        "11",
        "0",
        "01",
        "+1",
        "1 ",
        "",
        "special:jarvis",
        "e+1",
        "Background",
    ];
    for name in ["check_window", "pc_window"] {
        for place in wrong {
            // Outside of Hyprland no window is known, which would be said if anybody looked.
            let said = call(name, moving(place), setting()).unwrap();
            assert_eq!(said["failed"]["kind"], "refused", "{place:?} {said}");
        }
        for place in ["1", "10", "background"] {
            let said = call(name, moving(place), setting()).unwrap();
            assert_eq!(said["failed"]["kind"], "operation", "{place:?} {said}");
        }
    }
}

#[test]
fn what_is_too_late_or_not_wanted_any_more_is_not_done() {
    let open = listed(&[window(&json!({}))]);
    for (name, args) in [("pc_window", moving("3")), ("pc_window_close", closing())] {
        for (until, is_stopped, kind) in [
            (Some(-1.0), false, "operation"),
            (None, false, "operation"),
            (Some(60.0), true, "stopped"),
        ] {
            let mut setting = setting();
            setting["until"] = json!(until.map_or(0.0, later));
            if until.is_none() {
                setting.as_object_mut().unwrap().remove("until");
            }
            let told = takes(std::slice::from_ref(&open));
            let (said, ran) = ask(name, args.clone(), &setting, &open, told, is_stopped);
            assert_eq!(said["failed"]["kind"], kind, "{name} {said}");
            assert_eq!(ran, Vec::<String>::new(), "{name}");
        }
    }
}

/// Python says who asks and what the request read, and when it does not, nobody may.
#[test]
fn only_the_user_changes_and_closes_a_window_that_others_did_not_open() {
    let open = listed(&[window(&json!({}))]);
    let moved = listed(&[window(&json!({"workspace": {"address": "3"}}))]);
    let own = json!([["0xa1", "1a", "org.omarchy.editor", 7]]);
    let other = json!([["0xa1", "1b", "org.omarchy.editor", 7]]);
    let who = |more: Value| {
        let mut caller = user();
        for (name, value) in more.as_object().unwrap() {
            caller[name] = value.clone();
        }
        caller
    };
    let heard = json!({"foreign": true, "delegated": true});
    for (caller, opened, outside, may_move, may_close) in [
        (user(), json!([]), json!(false), true, true),
        (user(), json!([]), json!(true), true, false),
        (user(), json!([]), Value::Null, true, false),
        (who(heard.clone()), own.clone(), json!(false), true, true),
        (who(heard.clone()), other, json!(false), false, false),
        (who(heard), json!([]), json!(false), false, false),
        (
            who(json!({"foreign": true})),
            own,
            json!(false),
            false,
            false,
        ),
        (
            who(json!({"noted": "closed"})),
            json!([]),
            json!(false),
            false,
            false,
        ),
        (Value::Null, json!([]), json!(false), false, false),
    ] {
        let mut setting = setting();
        setting["caller"] = caller.clone();
        setting["opened"] = opened;
        setting["outside"] = outside.clone();
        if outside.is_null() {
            setting.as_object_mut().unwrap().remove("outside");
        }
        for (check, name, args, after, may) in [
            (
                "check_window",
                "pc_window",
                moving("3"),
                moved.clone(),
                may_move,
            ),
            (
                "check_close",
                "pc_window_close",
                closing(),
                listed(&[]),
                may_close,
            ),
        ] {
            for (name, commands) in [(check, 0), (name, 1)] {
                let told = takes(std::slice::from_ref(&after));
                let (said, ran) = ask(name, args.clone(), &setting, &open, told, false);
                assert_eq!(said["done"].is_object(), may, "{name} {caller} {said}");
                assert_eq!(said["failed"]["kind"] == "refused", !may, "{name} {said}");
                assert_eq!(ran.len(), if may { commands } else { 0 }, "{name} {ran:?}");
            }
        }
    }
}

/// A game is moved on the user's own words alone. A setting that does not say whether the PC played
/// something says that it may have.
#[test]
fn a_game_is_moved_only_on_the_users_own_words() {
    let game = |more: Value| {
        let mut game = window(&more);
        game["class"] = json!("editor.exe");
        game["tags"] = json!(["game*"]);
        listed(&[game])
    };
    let open = game(json!({"fullscreen": 2}));
    let there = json!({"address": "3"});
    let steps = [
        game(json!({})),
        game(json!({"workspace": there})),
        game(json!({"workspace": there, "fullscreen": 2})),
    ];
    let args = json!({"named": {"program": "editor.exe"}, "action": "move", "workspace": "3", "bound": bound()});
    for (name, value, may) in [
        ("overlap", json!(false), true),
        ("overlap", json!(true), false),
        ("overlap", Value::Null, false),
        ("scheduled", json!(true), false),
    ] {
        let mut setting = setting();
        setting["caller"][name] = value.clone();
        if value.is_null() {
            setting["caller"].as_object_mut().unwrap().remove(name);
        }
        let told = takes(&steps);
        let (said, ran) = ask("pc_window", args.clone(), &setting, &open, told, false);
        assert_eq!(said["done"]["ok"] == true, may, "{name} {value} {said}");
        assert_eq!(ran.len(), if may { 3 } else { 0 }, "{ran:?}");
    }
}

/// A game can crash when what is around it changes.
#[test]
fn a_window_beside_a_game_is_neither_changed_nor_closed() {
    let game = |place: &str| json!({"address": "0xb1", "mapped": true, "class": "x.exe", "workspace": {"address": place}, "fullscreen": 2});
    for (place, may) in [("1", false), ("5", true)] {
        let open = listed(&[window(&json!({})), game(place)]);
        for (name, args) in [
            ("check_window", moving("3")),
            ("pc_window", moving("3")),
            ("check_close", closing()),
            ("pc_window_close", closing()),
        ] {
            let told = takes(&[listed(&[game(place)])]);
            let (said, ran) = ask(name, args, &setting(), &open, told, false);
            assert_eq!(said["failed"]["kind"] == "refused", !may, "{name} {said}");
            assert_eq!(ran.is_empty(), !may || name.starts_with("check"), "{name}");
        }
    }
}

/// The user asked about another window than the one that has the address now.
#[test]
fn nothing_is_done_to_another_window_than_the_one_that_was_asked_about() {
    let open = listed(&[window(&json!({}))]);
    let without_number = listed(&[window(&json!({"stableId": "", "title": "Other"}))]);
    let bound = |mut args: Value, name: &str, value: &str| {
        args["bound"][name] = json!(value);
        args
    };
    let moves = || moving("3");
    let mut unbound = moving("3");
    unbound.as_object_mut().unwrap().remove("bound");
    for (name, args, open) in [
        ("pc_window", bound(moves(), "address", "0xa2"), &open),
        ("pc_window", bound(moves(), "stable", "1b"), &open),
        ("pc_window", bound(moves(), "stable", ""), &without_number),
        ("pc_window", unbound, &open),
        (
            "pc_window_close",
            bound(closing(), "address", "0xa2"),
            &open,
        ),
        ("pc_window_close", bound(closing(), "stable", "1b"), &open),
        (
            "pc_window_close",
            bound(closing(), "stable", ""),
            &without_number,
        ),
        (
            "pc_window_close",
            json!({"named": {"program": "editor"}}),
            &open,
        ),
    ] {
        let told = takes(&[listed(&[])]);
        let (said, ran) = ask(name, args.clone(), &setting(), open, told, false);
        assert_eq!(said["failed"]["kind"], "operation", "{args} {said}");
        assert_eq!(ran, Vec::<String>::new(), "{args}");
    }
}

/// Hyprland that is late may still do it. What it refused was not done.
#[test]
fn a_game_that_does_not_leave_fullscreen_yet_is_uncertain() {
    let open = listed(&[window(&json!({"fullscreen": 2}))]);
    for (answer, prefix, acted) in [
        ("ok", "Uncertain: ", true),
        ("", "Uncertain: ", true),
        ("error", "Failed: ", false),
    ] {
        let mut told = takes(std::slice::from_ref(&open));
        told.takes = VecDeque::from([answer.to_owned()]);
        let (said, ran) = ask("pc_window", moving("3"), &setting(), &open, told, false);
        let text = said["done"]["text"].as_str().unwrap();
        assert!(text.starts_with(prefix), "{answer:?} {text}");
        assert_eq!(said["done"]["acted"], acted, "{answer:?}");
        assert_eq!(ran.len(), 1);
    }
}

/// A list that takes a while is waited for, and one that never comes says nothing.
#[test]
fn a_change_is_waited_for() {
    let open = listed(&[window(&json!({}))]);
    let gone = listed(&[]);
    let mut told = takes(&[]);
    let turns = [String::new(), open.clone(), open.clone(), gone];
    told.after = VecDeque::from([VecDeque::from(turns)]);
    let start = std::time::Instant::now();
    let (said, _) = ask("pc_window_close", closing(), &setting(), &open, told, false);
    assert_eq!(said["done"]["ok"], true, "{said}");
    assert!(start.elapsed() > Duration::from_millis(300));
}

/// The programs and the screens are read before the windows, which are then as they are when one is
/// changed: the entry that tells that the program beside is no game goes with the look at them.
#[test]
fn the_windows_are_the_last_thing_looked_at_before_a_change() {
    let files = [(
        "entries/viewer.desktop",
        "[Desktop Entry]\nName=Viewer\nExec=viewer\n",
    )];
    let files = files.map(|(name, text)| (name.to_owned(), text.to_owned()));
    for fullscreen in [0, 2] {
        let root = Root::new(&BTreeMap::from(files.clone()));
        let (socket, entries) = (root.0.join("s"), root.0.join("entries"));
        let listener = UnixListener::bind(&socket).unwrap();
        let answers = thread::spawn(move || {
            let mut asked_for = Vec::new();
            let mut own = window(&json!({"fullscreen": fullscreen}));
            let viewer = window(&json!({"address": "0xb1", "class": "viewer", "fullscreen": 2}));
            loop {
                let mut stream = listener.accept().unwrap().0;
                let mut asked = [0; 4096];
                let size = stream.read(&mut asked).unwrap();
                let asked = str::from_utf8(&asked[..size]).unwrap().to_owned();
                let answer = match &*asked {
                    "" => return asked_for,
                    "j/monitors" => takes(&[]).screens,
                    "j/clients" => {
                        let _ = std::fs::remove_dir_all(&entries);
                        listed(&[own.clone(), viewer.clone()])
                    }
                    lua => {
                        if lua.contains("window.move") {
                            own["workspace"] = json!({"address": "special:jarvis"});
                        } else {
                            own["fullscreen"] = json!(if lua.contains("unset") { 0 } else { 2 });
                        }
                        "ok".to_owned()
                    }
                };
                asked_for.push(asked);
                stream.write_all(answer.as_bytes()).unwrap();
            }
        });
        let mut setting = setting();
        setting["socket"] = json!(socket);
        setting["entries"] = json!([root.0.join("entries")]);
        let said = call("pc_window", moving("background"), setting).unwrap();
        UnixStream::connect(&socket).unwrap(); // the end
        let asked = answers.join().unwrap();
        assert_eq!(said["done"]["ok"], true, "{said}");
        let steps = if fullscreen == 0 { 1 } else { 3 };
        let looks: Vec<_> = asked
            .iter()
            .enumerate()
            .filter(|(_, asked)| asked.starts_with("eval "))
            .map(|(at, _)| &asked[at - 2..at])
            .collect();
        assert_eq!(looks, vec![["j/monitors", "j/clients"]; steps], "{asked:?}");
    }
}
