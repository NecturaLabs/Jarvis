//! `open_app` and `open_url` with a stand-in for Hyprland that changes with every question, as Python
//! answers the shared cases too. Every command that Hyprland is told is compared.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

mod common;

use std::{
    collections::{BTreeMap, VecDeque},
    io::{Read as _, Write as _},
    os::unix::net::UnixListener,
    path::Path,
    process::{Child, Command},
    sync::{Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

use common::{Root, call, cases, later};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
struct Cases {
    open: Vec<Group>,
    /// An address, and why it may not be opened.
    urls: Vec<(String, Option<String>)>,
}

/// Calls on a PC with these programs.
#[derive(Deserialize)]
struct Group {
    files: BTreeMap<String, String>,
    apps: Value,
    checks: Vec<Check>,
    opens: Vec<Open>,
    /// The same page, given to the browser.
    pages: Vec<Page>,
}

#[derive(Deserialize)]
struct Check {
    app: String,
    words: String,
    installed: bool,
    answer: Value,
}

#[derive(Clone, Deserialize)]
struct Open {
    app: String,
    r#where: Option<String>,
    foreign: bool,
    stopped: bool,
    installed: bool,
    /// The process that this start began, among those of the windows.
    ours: Option<i64>,
    #[serde(flatten)]
    turns: Turns,
    answer: Value,
    ran: Vec<String>,
}

#[derive(Deserialize)]
struct Page {
    #[serde(flatten)]
    turns: Turns,
    answer: Value,
    ran: Vec<String>,
}

const PAGE: &str = r"https://a.example/it's?a=1&b=\%22;x";

/// What Hyprland answers, one after the other, and the last from then on. Empty: nothing.
#[derive(Clone, Deserialize)]
struct Turns {
    lists: VecDeque<String>,
    screens: VecDeque<String>,
    takes: VecDeque<String>,
}

fn next(turns: &mut VecDeque<String>) -> String {
    if turns.len() > 1 {
        turns.pop_front().unwrap()
    } else {
        turns[0].clone()
    }
}

const MARK: &str = "JARVIS_OPENED";

/// What a start of a program has begun: a process that does nothing, with the mark that it was given.
struct Begun {
    process: Child,
    mark: String,
}

impl Begun {
    fn new(lua: &str) -> Option<Self> {
        let (_, after) = lua.split_once(&format!("] {MARK}="))?;
        let mark = after.split(' ').next().unwrap().to_owned();
        assert!(mark.len() >= 32, "{mark}");
        let mut sleep = Command::new("/usr/bin/sleep");
        let process = sleep.arg("60").env_clear().env(MARK, &mark).spawn();
        let process = process.unwrap();
        // For a moment after the start a process has no environment yet, and no window either.
        let environment = format!("/proc/{}/environ", process.id());
        while std::fs::read(&environment).unwrap().is_empty() {
            thread::sleep(Duration::from_millis(1));
        }
        Some(Self { process, mark })
    }
}

impl Drop for Begun {
    fn drop(&mut self) {
        self.process.kill().unwrap();
        self.process.wait().unwrap();
    }
}

/// A list with the process that was begun in the place of the one that a case names.
fn with_begun(list: &str, ours: Option<i64>, begun: Option<&Begun>) -> String {
    let (Some(ours), Some(begun)) = (ours, begun) else {
        return list.to_owned();
    };
    let Ok(mut windows) = serde_json::from_str::<Vec<Value>>(list) else {
        return list.to_owned();
    };
    for window in &mut windows {
        if window["pid"] == ours {
            window["pid"] = json!(begun.process.id());
        }
    }
    json!(windows).to_string()
}

type Told = Arc<Mutex<(Vec<String>, Option<Begun>)>>;

/// Answers by turns, and gives what it was told to run and what that began.
fn hyprland(socket: &Path, mut turns: Turns, ours: Option<i64>) -> Told {
    let listener = UnixListener::bind(socket).unwrap();
    let ran = Told::default();
    let told = ran.clone();
    thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let mut asked = vec![0; 1 << 16];
            let size = stream.read(&mut asked).unwrap();
            let asked = str::from_utf8(&asked[..size]).unwrap();
            let answer = match asked {
                "j/clients" => {
                    let begun = &told.lock().unwrap().1;
                    with_begun(&next(&mut turns.lists), ours, begun.as_ref())
                }
                "j/monitors" => next(&mut turns.screens),
                "" => return, // the test is over
                _ => {
                    let lua = asked.strip_prefix("eval ").unwrap();
                    let mut told = told.lock().unwrap();
                    if told.0.is_empty() {
                        told.1 = Begun::new(lua);
                    }
                    told.0.push(lua.to_owned());
                    drop(told);
                    next(&mut turns.takes)
                }
            };
            let answer = match &*answer {
                "slow" => {
                    thread::sleep(Duration::from_secs(1));
                    "ok"
                }
                "hangs" => {
                    thread::sleep(Duration::from_secs(7));
                    ""
                }
                answer => answer,
            };
            let _ = stream.write_all(answer.as_bytes());
        }
    });
    ran
}

fn caller(foreign: bool) -> Value {
    json!({"foreign": foreign, "delegated": foreign, "sandboxed": false, "noted": "", "scheduled": false})
}

fn setting(root: &Root, apps: &Value, installed: bool, words: &str, foreign: bool) -> Value {
    json!({
        "caller": caller(foreign),
        "apps": apps,
        "installed": installed,
        "words": words,
        "entries": [root.0.join("entries")],
        "steam": [root.0.join("steam")],
        "until": later(60.0),
    })
}

#[test]
fn programs_are_known_by_their_names_as_the_cases_say() {
    for group in cases::<Cases>().open {
        let root = Root::new(&group.files);
        for case in group.checks {
            let setting = setting(&root, &group.apps, case.installed, &case.words, false);
            let mut said = call("check_app", json!({"app": case.app}), setting).unwrap();
            if let Some(failed) = said.get_mut("failed").and_then(Value::as_object_mut) {
                failed.remove("open");
            }
            assert_eq!(said, case.answer, "{} {:?}", case.app, case.words);
        }
    }
}

fn opens_as_said(root: &Root, apps: &Value, case: Open) -> Result<(), String> {
    let folder = Root::new(&BTreeMap::new());
    let socket = folder.0.join("s");
    let ran = hyprland(&socket, case.turns.clone(), case.ours);
    let mut setting = setting(root, apps, case.installed, "", case.foreign);
    setting["socket"] = json!(socket);
    let mut args = json!({"app": case.app});
    if let Some(place) = &case.r#where {
        args["where"] = json!(place);
    }
    // What is cut short before it was started is not started: a test of its own.
    let is_stopped = || case.stopped && !ran.lock().unwrap().0.is_empty();
    let mut said = jarvis_tools_desktop::call("open_app", args, setting, &is_stopped).unwrap();
    let _ = std::os::unix::net::UnixStream::connect(&socket); // ends the stand-in
    if let Some(failed) = said.get_mut("failed").and_then(Value::as_object_mut) {
        failed.remove("open");
    }
    if let Some(done) = said.get_mut("done").and_then(Value::as_object_mut) {
        let since = done.remove("since").unwrap().as_u64().unwrap();
        let mut opened = done.remove("opened").unwrap();
        for window in opened.as_array_mut().unwrap() {
            let begun = &ran.lock().unwrap().1;
            if begun
                .as_ref()
                .is_some_and(|it| window[3] == it.process.id())
            {
                window[3] = json!(case.ours);
            }
        }
        let is_open = opened != json!([]);
        assert!(!is_open || since > 0);
        said["opened"] = if case.foreign { opened } else { Value::Null };
    }
    let about = || {
        format!(
            "{} on {:?}\n{:#?}",
            case.app, case.r#where, case.turns.lists
        )
    };
    if said != case.answer {
        return Err(format!("{said}\n{}\n{}", case.answer, about()));
    }
    let (ran, begun) = &*ran.lock().unwrap();
    let mark = begun.as_ref().map_or("", |begun| &*begun.mark);
    let marked = |lua: &String| match mark {
        "" => lua.clone(),
        mark => lua.replace(&format!("{MARK}={mark} "), &format!("{MARK}=MARK ")),
    };
    let ran: Vec<_> = ran.iter().map(marked).collect();
    if ran != case.ran {
        return Err(format!("{ran:#?}\n{:#?}\n{}", case.ran, about()));
    }
    Ok(())
}

/// It waits for real, so the cases run beside one another.
#[test]
fn programs_are_opened_as_the_cases_say() {
    let groups = cases::<Cases>().open;
    let roots: Vec<_> = groups.iter().map(|group| Root::new(&group.files)).collect();
    let mut left = Vec::new();
    for (group, root) in groups.iter().zip(&roots) {
        left.extend(
            group
                .opens
                .iter()
                .map(|case| (root, &group.apps, case.clone())),
        );
    }
    let left = Mutex::new(left);
    let wrong = Mutex::new(Vec::new());
    thread::scope(|scope| {
        for _ in 0..200 {
            scope.spawn(|| {
                loop {
                    let Some((root, apps, case)) = left.lock().unwrap().pop() else {
                        return;
                    };
                    if let Err(why) = opens_as_said(root, apps, case) {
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

#[test]
fn pages_are_opened_as_the_cases_say() {
    for group in cases::<Cases>().open {
        let root = Root::new(&group.files);
        for case in group.pages {
            let folder = Root::new(&BTreeMap::new());
            let socket = folder.0.join("s");
            let ran = hyprland(&socket, case.turns, None);
            let mut setting = setting(&root, &group.apps, true, "", false);
            setting["socket"] = json!(socket);
            let mut said = call("open_url", json!({"url": PAGE}), setting).unwrap();
            if let Some(failed) = said.get_mut("failed").and_then(Value::as_object_mut) {
                failed.remove("open");
            }
            assert_eq!(said, case.answer);
            assert_eq!(ran.lock().unwrap().0, case.ran);
        }
    }
}

/// Before the start nothing was opened, and after it nobody knows.
#[test]
fn a_desktop_that_hangs_opens_nothing_or_nobody_knows() {
    let root = Root::new(&BTreeMap::new());
    for (name, args, setting) in acts(&root) {
        let hangs = || VecDeque::from(["hangs".to_owned()]);
        let (lists, takes) = (
            Turns {
                lists: hangs(),
                ..plain()
            },
            Turns {
                takes: hangs(),
                ..plain()
            },
        );
        for (turns, kind, told) in [(lists, "operation", 0), (takes, "uncertain", 1)] {
            let folder = Root::new(&BTreeMap::new());
            let socket = folder.0.join("s");
            let ran = hyprland(&socket, turns, None);
            let mut setting = setting.clone();
            setting["socket"] = json!(socket);
            let said = call(name, args.clone(), setting).unwrap();
            assert_eq!(said["failed"]["kind"], kind, "{name} {said}");
            assert_eq!(ran.lock().unwrap().0.len(), told, "{name}");
        }
    }
}

/// Hyprland with nothing open, which takes everything.
fn plain() -> Turns {
    let one = |answer: &str| VecDeque::from([answer.to_owned()]);
    Turns {
        lists: one("[]"),
        screens: one(r#"[{"activeWorkspace": {"address": "1"}}]"#),
        takes: one("ok"),
    }
}

/// Each tool with what it is asked, and where Hyprland is told of it.
fn acts(root: &Root) -> [(&'static str, Value, Value); 2] {
    let apps = json!({"editor": {"command": ["editor"], "window": "^editor$"}});
    let setting = setting(root, &apps, false, "", false);
    [
        ("open_app", json!({"app": "editor"}), setting.clone()),
        ("open_url", json!({"url": "https://a.example/"}), setting),
    ]
}

#[test]
fn what_is_too_late_or_not_wanted_any_more_is_not_opened() {
    let root = Root::new(&BTreeMap::new());
    for (name, args, setting) in acts(&root) {
        let try_it = |until: Option<f64>, is_stopped: bool| {
            let folder = Root::new(&BTreeMap::new());
            let socket = folder.0.join("s");
            let ran = hyprland(&socket, plain(), None);
            let mut setting = setting.clone();
            setting["socket"] = json!(socket);
            match until {
                Some(seconds) => setting["until"] = json!(later(seconds)),
                None => drop(setting.as_object_mut().unwrap().remove("until")),
            }
            let said =
                jarvis_tools_desktop::call(name, args.clone(), setting, &|| is_stopped).unwrap();
            assert_eq!(ran.lock().unwrap().0, Vec::<String>::new(), "{name}");
            said["failed"].clone()
        };
        for until in [Some(-1.0), None] {
            let failed = try_it(until, false);
            assert_eq!(failed["kind"], "operation", "{name}");
            assert!(failed["text"].as_str().unwrap().contains("too long"));
        }
        assert_eq!(try_it(Some(60.0), true)["kind"], "stopped", "{name}");
    }
}

/// It was started, so that is said, and its window stays where it comes up.
#[test]
fn a_program_whose_wait_is_cut_short_is_said_to_be_started() {
    let root = Root::new(&BTreeMap::new());
    let [(name, args, mut setting), _] = acts(&root);
    let astray = r#"[{"address": "0xa1", "class": "editor", "workspace": {"address": "3"}}]"#;
    let folder = Root::new(&BTreeMap::new());
    let socket = folder.0.join("s");
    let turns = Turns {
        lists: VecDeque::from(["[]", "[]", astray].map(ToOwned::to_owned)),
        ..plain()
    };
    let ran = hyprland(&socket, turns, None);
    setting["socket"] = json!(socket);
    let is_stopped = || !ran.lock().unwrap().0.is_empty();
    let said = jarvis_tools_desktop::call(name, args, setting, &is_stopped).unwrap();
    let text = said["done"]["text"].as_str().unwrap();
    assert!(
        text.contains("was started") && text.contains("cut short"),
        "{text}"
    );
    assert_eq!(said["done"]["ok"], false);
    assert_eq!(ran.lock().unwrap().0.len(), 1);
}

#[test]
fn nothing_is_opened_whose_windows_are_told_by_an_expression_that_is_not_understood() {
    let root = Root::new(&BTreeMap::new());
    let folder = Root::new(&BTreeMap::new());
    let socket = folder.0.join("s");
    let ran = hyprland(&socket, plain(), None);
    let apps = json!({"editor": {"command": ["editor"], "window": "("}});
    let mut setting = setting(&root, &apps, false, "", false);
    setting["socket"] = json!(socket);
    assert_eq!(call("open_app", json!({"app": "editor"}), setting), None);
    assert!(ran.lock().unwrap().0.is_empty());
}

/// A program whose windows are known to be no game's.
fn no_game() -> Value {
    json!({"editor": {"command": ["editor"], "window": "^org.omarchy.editor$"}})
}

/// Its window came up on 3, and was sent to 4. A game that turns fullscreen can crash of a window that
/// joins it or leaves it, and a window that the user made fullscreen stays.
#[test]
fn only_a_window_that_disturbs_nothing_is_moved() {
    let root = Root::new(&BTreeMap::new());
    let window = |address: &str, place: &str, fullscreen: u8| json!({"address": address, "class": "org.omarchy.editor", "workspace": {"address": place}, "fullscreen": fullscreen});
    let game = |place: &str| json!({"address": "0xb1", "class": "x", "workspace": {"address": place}, "fullscreen": 2, "tags": ["game*"]});
    let astray = || window("0xa1", "3", 0);
    for (windows, is_moved) in [
        (vec![astray()], true),
        (vec![astray(), game("5")], true),
        (vec![astray(), game("3")], false),
        (vec![astray(), game("4")], false),
        (vec![window("0xa1", "3", 1), window("0xa2", "4", 0)], false),
    ] {
        let [(name, mut args, _), _] = acts(&root);
        let mut setting = setting(&root, &no_game(), false, "", false);
        let folder = Root::new(&BTreeMap::new());
        let socket = folder.0.join("s");
        let listed = Value::from(windows).to_string();
        let turns = Turns {
            lists: VecDeque::from(["[]".to_owned(), listed.clone()]),
            ..plain()
        };
        let ran = hyprland(&socket, turns, None);
        setting["socket"] = json!(socket);
        args["where"] = json!("4");
        let said = call(name, args, setting).unwrap();
        let ran = &ran.lock().unwrap().0;
        let moves = ran.iter().filter(|lua| lua.contains("0xa1")).count();
        assert_eq!(moves > 0, is_moved, "{listed}");
        // The stand-in moves nothing, so it is said to have stayed.
        assert_eq!(said["done"]["ok"], false, "{listed}");
    }
}

/// It has no address, class or title, and is a fullscreen window all the same.
#[test]
fn a_fullscreen_window_with_odd_fields_is_still_seen() {
    let root = Root::new(&BTreeMap::new());
    let [(name, args, mut setting), _] = acts(&root);
    let socket = root.0.join("s");
    let odd = r#"[{"address": null, "workspace": {"name": "1"}, "fullscreen": 2}]"#;
    let turns = Turns {
        lists: VecDeque::from([odd.to_owned()]),
        ..plain()
    };
    let ran = hyprland(&socket, turns, None);
    setting["socket"] = json!(socket);
    let said = call(name, args, setting).unwrap();
    assert_eq!(said["failed"]["kind"], "refused", "{said}");
    assert_eq!(ran.lock().unwrap().0.len(), 0);
}

/// What shows fullscreen may be there for another reason, so it is not said to be the new window.
#[test]
fn a_fullscreen_window_is_not_taken_for_the_one_that_was_opened() {
    let root = Root::new(&BTreeMap::new());
    let folder = Root::new(&BTreeMap::new());
    let socket = folder.0.join("s");
    let full = r#"[{"address": "0xa1", "class": "org.omarchy.editor", "workspace": {"address": "1"}, "fullscreen": 2}]"#;
    let turns = Turns {
        lists: VecDeque::from(["[]", full].map(ToOwned::to_owned)),
        ..plain()
    };
    hyprland(&socket, turns, None);
    let mut setting = setting(&root, &no_game(), false, "", false);
    setting["socket"] = json!(socket);
    let start = Instant::now();
    let is_stopped = || start.elapsed() > Duration::from_secs(2);
    let args = json!({"app": "editor"});
    let said = jarvis_tools_desktop::call("open_app", args, setting, &is_stopped).unwrap();
    assert!(
        said["done"]["text"].as_str().unwrap().contains("cut short"),
        "{said}"
    );
}

/// It is put into what Hyprland runs, so nothing else than a place is, whatever Python let through.
#[test]
fn a_place_that_is_none_is_refused_before_anything_is_read() {
    let root = Root::new(&BTreeMap::new());
    let wrong = [
        "1 silent] x",
        "1, follow = true",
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
    for (place, may) in wrong
        .map(|place| (place, false))
        .into_iter()
        .chain([("10", true), ("background", true)])
    {
        let [(name, mut args, mut setting), _] = acts(&root);
        let folder = Root::new(&BTreeMap::new());
        let socket = folder.0.join("s");
        // The list says that it is open already, unless nobody looks.
        let open = r#"[{"address": "0xa1", "class": "editor", "workspace": {"address": "1"}}]"#;
        let turns = Turns {
            lists: VecDeque::from([open.to_owned()]),
            ..plain()
        };
        let ran = hyprland(&socket, turns, None);
        setting["socket"] = json!(socket);
        args["where"] = json!(place);
        let said = call(name, args, setting).unwrap();
        assert_eq!(said["done"].is_object(), may, "{place:?} {said}");
        assert_eq!(
            said["failed"]["kind"] == "refused",
            !may,
            "{place:?} {said}"
        );
        assert!(ran.lock().unwrap().0.is_empty());
    }
}

/// Hyprland was told, and goes, or says nothing.
#[test]
fn a_start_that_is_not_answered_may_have_opened_something() {
    let root = Root::new(&BTreeMap::new());
    for (name, args, setting) in acts(&root) {
        for (answer, kind) in [("", "uncertain"), (" \n", "uncertain"), ("no", "operation")] {
            let folder = Root::new(&BTreeMap::new());
            let socket = folder.0.join("s");
            let turns = Turns {
                takes: VecDeque::from([answer.to_owned()]),
                ..plain()
            };
            let ran = hyprland(&socket, turns, None);
            let mut setting = setting.clone();
            setting["socket"] = json!(socket);
            let said = call(name, args.clone(), setting).unwrap();
            assert_eq!(said["failed"]["kind"], kind, "{name} {answer:?} {said}");
            assert_eq!(ran.lock().unwrap().0.len(), 1);
        }
    }
}

/// Starting something takes Hyprland longer than a list.
#[test]
fn a_start_is_waited_for_longer_than_a_list() {
    let root = Root::new(&BTreeMap::new());
    let [_, (name, args, mut setting)] = acts(&root);
    let folder = Root::new(&BTreeMap::new());
    let socket = folder.0.join("s");
    let turns = Turns {
        takes: VecDeque::from(["slow".to_owned()]),
        ..plain()
    };
    hyprland(&socket, turns, None);
    setting["socket"] = json!(socket);
    let said = call(name, args, setting).unwrap();
    assert!(said["done"].is_object(), "{said}");
}

/// The user, and those who may act for them, and for a page only the user, now.
#[test]
fn only_those_who_may_open_something() {
    let root = Root::new(&BTreeMap::new());
    let who = |key: &str, value: Value| {
        let mut caller = caller(false);
        caller[key] = value;
        caller
    };
    let callers = [
        (caller(false), true, true),
        (who("scheduled", json!(true)), true, false),
        (caller(true), true, false),
        (who("foreign", json!(true)), false, false),
        (who("noted", json!("closed")), false, false),
        (Value::Null, false, false),
    ];
    for (caller, app, page) in callers {
        for ((name, args, mut setting), may) in acts(&root).into_iter().zip([app, page]) {
            let folder = Root::new(&BTreeMap::new());
            let socket = folder.0.join("s");
            let ran = hyprland(&socket, plain(), None);
            setting["socket"] = json!(socket);
            setting["caller"] = caller.clone();
            let is_stopped = || !ran.lock().unwrap().0.is_empty();
            let said = jarvis_tools_desktop::call(name, args, setting, &is_stopped).unwrap();
            assert_eq!(said["failed"].is_null(), may, "{name} {caller} {said}");
            assert_eq!(
                ran.lock().unwrap().0.len(),
                usize::from(may),
                "{name} {caller}"
            );
        }
    }
}

/// One that may be opened gets as far as to Hyprland, which is not there.
#[test]
fn addresses_are_taken_and_refused_as_the_cases_say() {
    let away = "the window list could not be read";
    for (url, why) in cases::<Cases>().urls {
        let setting = json!({"caller": caller(false), "until": later(60.0)});
        let said = call("open_url", json!({"url": url}), setting).unwrap();
        let text = said["failed"]["text"].as_str().unwrap();
        assert!(
            text.starts_with(why.as_deref().unwrap_or(away)),
            "{url:?} {text}"
        );
        let kind = if why.is_some() {
            "refused"
        } else {
            "operation"
        };
        assert_eq!(said["failed"]["kind"], kind, "{url:?}");
    }
}

/// The programs and the screens are read before the windows, which are then as they are when it starts:
/// the entry that tells that the fullscreen program is no game goes with the look at them.
#[test]
fn the_windows_are_the_last_thing_looked_at_before_a_start() {
    for name in ["open_app", "open_url"] {
        let files = [(
            "entries/viewer.desktop",
            "[Desktop Entry]\nName=Viewer\nExec=viewer\n",
        )];
        let files = files.map(|(name, text)| (name.to_owned(), text.to_owned()));
        let root = Root::new(&BTreeMap::from(files));
        let (socket, entries) = (root.0.join("s"), root.0.join("entries"));
        let listener = UnixListener::bind(&socket).unwrap();
        let answers = thread::spawn(move || {
            let mut asked_for = Vec::new();
            loop {
                let mut stream = listener.accept().unwrap().0;
                let mut asked = [0; 4096];
                let size = stream.read(&mut asked).unwrap();
                let asked = str::from_utf8(&asked[..size]).unwrap().to_owned();
                let answer = match &*asked {
                    "" => return asked_for,
                    "j/monitors" => r#"[{"activeWorkspace": {"address": "2"}}]"#,
                    "j/clients" if asked_for.contains(&"j/clients".to_owned()) => {
                        r#"[{"address": "0xa1", "class": "editor", "workspace": {"address": "1"}, "pid": 7}]"#
                    }
                    "j/clients" => {
                        std::fs::remove_dir_all(&entries).unwrap();
                        r#"[{"address": "0xb1", "class": "viewer", "workspace": {"address": "2"}, "pid": 8, "fullscreen": 2}]"#
                    }
                    _ => "ok",
                };
                asked_for.push(asked);
                stream.write_all(answer.as_bytes()).unwrap();
            }
        });
        let apps = json!({"editor": {"command": ["editor"], "window": "^editor$"}});
        let mut setting = setting(&root, &apps, false, "", false);
        setting["socket"] = json!(socket);
        let args = if name == "open_app" {
            json!({"app": "editor"})
        } else {
            json!({"url": PAGE})
        };
        let said = call(name, args, setting).unwrap();
        std::os::unix::net::UnixStream::connect(&socket).unwrap(); // the end
        let asked = answers.join().unwrap();
        assert!(said["done"].is_object(), "{said}");
        assert_eq!(asked[..2], ["j/monitors", "j/clients"], "{name}");
        assert!(asked[2].starts_with("eval "), "{name} {asked:?}");
    }
}
