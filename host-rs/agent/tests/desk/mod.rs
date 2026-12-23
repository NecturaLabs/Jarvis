//! The windows, the screen and the sound of a PC that is made up: what stands in for Hyprland and for
//! the programs is known by the environment, so each test is a process of its own. Nothing here reaches
//! the desktop, the sound or the clipboard of whoever runs it.

use std::{
    env,
    fs::{self, Permissions},
    io::{Read as _, Write as _},
    os::unix::{fs::PermissionsExt as _, net::UnixListener},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{Arc, Mutex, MutexGuard, PoisonError},
    thread,
};

use jarvis_agent::tool::{Done, Failed, How};
use jarvis_gate::{Args, Request};
use jarvis_system::scope::Stop;
use serde_json::{Value, json};

use super::{PNG, Tools, Turn};

const APART: &str = "JARVIS_TEST_APART";

/// Runs a test again in a process that knows of nothing but its own folder.
fn apart(name: &str, test: fn(&Path)) {
    if let Some(folder) = env::var_os(APART) {
        return test(Path::new(&folder));
    }
    let folder = tempfile::tempdir().unwrap();
    let programs = format!("{}:/usr/bin", folder.path().join("bin").display());
    let mut again = Command::new(env::current_exe().unwrap());
    again
        .args([&format!("desk::{name}"), "--exact", "--nocapture"])
        .env_clear()
        .env(APART, folder.path())
        .env("PATH", programs)
        .env("XDG_RUNTIME_DIR", folder.path())
        .env("HYPRLAND_INSTANCE_SIGNATURE", "none")
        .env("PIPEWIRE_REMOTE", "/nonexistent");
    let ended = again.output().unwrap();
    let said = String::from_utf8_lossy(&ended.stdout);
    let wrong = String::from_utf8_lossy(&ended.stderr);
    assert!(
        ended.status.success() && said.contains("1 passed"),
        "{said}{wrong}"
    );
}

/// A program that stands in for one of this name, and writes down how it was called.
fn program(folder: &Path, name: &str, does: &str) {
    let path = folder.join("bin").join(name);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let script = format!("#!/bin/sh\necho \"{name} $*\" >> \"$XDG_RUNTIME_DIR/said\"\n{does}\n");
    fs::write(&path, script).unwrap();
    fs::set_permissions(&path, Permissions::from_mode(0o700)).unwrap();
}

fn said(folder: &Path) -> String {
    fs::read_to_string(folder.join("said")).unwrap_or_default()
}

/// What stands in for Hyprland.
#[derive(Default)]
struct Screen {
    windows: Vec<Value>,
    /// What it was told to do.
    told: Vec<String>,
    /// What it started, which ends with the test.
    started: Vec<Child>,
    /// Ends the request as soon as something is told, and answers nothing.
    ends: Option<Stop>,
}

/// Stands in for as long as a test has it.
struct Stand(Arc<Mutex<Screen>>);

fn window(number: usize, class: &str, title: &str, pid: u32) -> Value {
    json!({
        "address": format!("0x{number}"), "stableId": format!("{number}a"), "class": class,
        "title": title, "pid": pid, "workspace": {"id": 1, "name": "1"}, "monitor": 0,
        "at": [0, 0], "size": [1, 1], "mapped": true, "floating": false, "fullscreen": 0,
        "focusHistoryID": number,
    })
}

impl Stand {
    fn screen(&self) -> MutexGuard<'_, Screen> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn new(folder: &Path, windows: &[Value]) -> Self {
        let place = folder.join("hypr/none");
        fs::create_dir_all(&place).unwrap();
        let listener = UnixListener::bind(place.join(".socket.sock")).unwrap();
        let screen = Screen {
            windows: windows.to_vec(),
            ..Screen::default()
        };
        let stand = Self(Arc::new(Mutex::new(screen)));
        let shared = stand.0.clone();
        thread::spawn(move || {
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut request = vec![0; 1 << 16];
                let length = stream.read(&mut request).unwrap();
                let request = String::from_utf8_lossy(&request[..length]);
                let answer = shared.lock().unwrap().answer(&request);
                let _ = stream.write_all(answer.as_bytes());
            }
        });
        stand
    }
}

impl Screen {
    fn answer(&mut self, request: &str) -> String {
        match request {
            "j/clients" => return json!(self.windows).to_string(),
            "j/monitors" => {
                return json!([{
                    "id": 0, "name": "A", "width": 9, "height": 9, "x": 0, "y": 0, "scale": 1,
                    "focused": true, "activeWorkspace": {"id": 1, "name": "1"},
                    "specialWorkspace": {"id": 0, "name": ""},
                }])
                .to_string();
            }
            _ => self.told.push(request.into()),
        }
        if let Some(stop) = &self.ends {
            stop.set();
            return String::new();
        }
        if let Some(start) = request.strip_prefix("eval hl.exec_cmd(") {
            let mark = start.split_once("JARVIS_OPENED=").map(|(_, rest)| rest);
            let mark = mark.map(|rest| rest.split_once(' ').unwrap().0);
            let mut sleep = Command::new("/usr/bin/sleep");
            sleep
                .arg("30")
                .env("JARVIS_OPENED", mark.unwrap_or_default());
            sleep.stdout(Stdio::null()).stderr(Stdio::null());
            let sleep = sleep.spawn().unwrap();
            let number = self.windows.len() + 1;
            self.windows
                .push(window(number, "teapot", "New", sleep.id()));
            self.started.push(sleep);
        } else if request.contains("window.close(") {
            let is_it = |window: &Value| {
                request.contains(&format!(
                    "address:{}\"",
                    window["address"].as_str().unwrap()
                ))
            };
            self.windows.retain(|window| !is_it(window));
        } else if let Some((_, to)) = request.split_once("fullscreen({") {
            let to = if to.contains("unset") { 0 } else { 2 };
            self.windows[0]["fullscreen"] = to.into();
        }
        "ok".into()
    }
}

impl Drop for Stand {
    fn drop(&mut self) {
        for started in &mut self.screen().started {
            let _ = started.kill();
            let _ = started.wait();
        }
    }
}

impl Turn<'_> {
    /// Lists the windows. The model reads what `reads` leaves of it.
    fn lists(&mut self, reads: fn(&str) -> &str) {
        self.moment.message += 1;
        self.with("pc_windows", &Args::new(), |group, asked| {
            let done = group.run(asked).unwrap();
            assert_eq!(done.origin, "process");
            group.delivered(asked, reads(&done.text));
        });
    }

    fn calls(&mut self, tool: &str, args: &Value) -> Result<Done, Failed> {
        let bound = self.binds(tool, args)?;
        self.with(tool, &bound, |group, asked| group.run(asked))
    }

    fn summary(&self, tool: &str, args: &Value) -> String {
        let args = args.as_object().unwrap();
        self.with(tool, args, |group, asked| group.summary(asked))
    }
}

fn why<T: std::fmt::Debug>(done: Result<T, Failed>, how: How) -> String {
    let failed = done.unwrap_err();
    assert_eq!(failed.how, how, "{}", failed.why);
    failed.why
}

fn heard() -> Request {
    Request {
        foreign: true,
        delegated: true,
        ..Request::default()
    }
}

fn after(origin: &str) -> Request {
    Request {
        outside: [origin.to_owned()].into_iter().collect(),
        ..Request::default()
    }
}

#[test]
fn a_window_is_closed_only_by_a_number_that_the_model_has_read() {
    apart(
        "a_window_is_closed_only_by_a_number_that_the_model_has_read",
        |folder| {
            let two = [window(1, "pot", "Tea", 1), window(2, "cup", "Tea", 1)];
            let (home, stand) = (Tools::new(""), Stand::new(folder, &two));
            let mut turn = Turn::new(&home, Request::default());
            let call = json!({"window": 2});
            let closes =
                |turn: &mut Turn<'_>| why(turn.binds("pc_window_close", &call), How::Failed);
            assert!(closes(&mut turn).starts_with("window 2 was not listed"));
            turn.lists(|text| text);
            // Beside the list, in one message, the number is a guess.
            turn.moment.message -= 1;
            assert!(closes(&mut turn).contains("was not read yet"));
            // A line that was cut from the list was never read. The one before it was.
            turn.lists(|text| &text[..text.len() - 1]);
            assert!(closes(&mut turn).contains("was not listed"));
            turn.binds("pc_window_close", &json!({"window": 1}))
                .unwrap();
            // Another request was shown nothing.
            turn.lists(|text| text);
            let once = std::mem::take(&mut turn.moment.once);
            assert!(closes(&mut turn).contains("was not listed"));
            turn.moment.once = once;
            // Only the numbers of the last list count.
            turn.lists(|text| text);
            let cup = stand.screen().windows.pop().unwrap();
            turn.lists(|text| text);
            assert!(closes(&mut turn).contains("was not listed"));
            stand.screen().windows.push(cup);
            turn.lists(|text| text);

            let bound = turn.binds("pc_window_close", &call).unwrap();
            let expected = json!({
                "window": 2, "address": "0x2", "stable": "2a", "app": "cup", "title": "Tea",
            });
            assert_eq!(json!(bound), expected);
            let summary = turn.summary("pc_window_close", &expected);
            assert_eq!(summary, "close the cup window called Tea");
            assert!(stand.screen().told.is_empty());
            let run = |turn: &Turn<'_>| {
                turn.with("pc_window_close", &bound, |group, asked| group.run(asked))
            };
            let done = run(&turn).unwrap();
            assert_eq!(
                (&*done.text, &*done.origin),
                ("Closed the cup window.", "process")
            );
            // Another that took its place is not what was bound.
            stand.screen().windows.push(window(2, "mug", "Tea", 1));
            assert!(why(run(&turn), How::Failed).contains("no longer open"));
            assert_eq!(stand.screen().told.len(), 1);
        },
    );
}

#[test]
fn a_window_of_the_user_is_not_changed_for_others_or_closed_for_what_was_read() {
    apart(
        "a_window_of_the_user_is_not_changed_for_others_or_closed_for_what_was_read",
        |folder| {
            let home =
                Tools::new("[apps.programs]\ntea = { command = [\"tea\"], window = \"teapot\" }\n");
            let stand = Stand::new(folder, &[window(1, "pot", "Tea", 1)]);
            let pot = json!({"program": "pot"});
            let shows = json!({"program": "pot", "action": "focus"});
            let noted = Request {
                noted: "timed_out".into(),
                ..Request::default()
            };
            for (request, may_change, may_close) in [
                (Request::default(), true, true),
                (after("process"), true, true),
                (after("memory"), true, true),
                (after("web"), true, false),
                (noted, false, false),
                (heard(), false, false), // it did not open it
            ] {
                let told = format!("{request:?}");
                let mut turn = Turn::new(&home, request);
                for (tool, args, may) in [
                    ("pc_window", &shows, may_change),
                    ("pc_window_close", &pot, may_close),
                ] {
                    match turn.binds(tool, args) {
                        Ok(_) => assert!(may, "{tool} {told}"),
                        Err(failed) => {
                            assert!(!may && failed.how == How::Refused, "{tool} {told}");
                        }
                    }
                }
            }

            // What the user has opened stays theirs, and what others have opened is those others'.
            let tea = json!({"app": "tea", "where": "1"});
            let own = json!({"program": "teapot"});
            let opens = |request: Request| {
                let done = Turn::new(&home, request).calls("open_app", &tea).unwrap();
                assert!(done.is_ok, "{done:?}");
            };
            opens(Request::default());
            let closes = || Turn::new(&home, heard()).calls("pc_window_close", &own);
            why(closes(), How::Refused);
            stand.screen().windows.pop().unwrap();
            opens(heard());
            let theirs = stand.screen().windows.last().unwrap().clone();
            let read = Request {
                outside: ["web".to_owned()].into_iter().collect(),
                ..heard()
            };
            let refused = Turn::new(&home, read).calls("pc_window_close", &own);
            assert!(why(refused, How::Refused).contains("a web page"));
            assert_eq!(closes().unwrap().text, "Closed the teapot window.");
            // It is forgotten once it is closed: its place may be another's by now.
            Turn::new(&home, Request::default()).lists(|text| text);
            stand.screen().windows.push(theirs);
            why(closes(), How::Refused);
            // Who may not close anything is not told what is open.
            let others = Request {
                delegated: false,
                ..heard()
            };
            let unlisted = Turn::new(&home, others).calls("pc_window_close", &json!({"window": 9}));
            why(unlisted, How::Refused);
        },
    );
}

#[test]
fn a_game_leaves_fullscreen_only_when_that_was_asked_for() {
    apart(
        "a_game_leaves_fullscreen_only_when_that_was_asked_for",
        |folder| {
            let mut game = window(1, "steam_app_7", "Tea", 1);
            game["fullscreen"] = 2.into();
            let (home, stand) = (Tools::new(""), Stand::new(folder, &[game]));
            let call = json!({"program": "steam_app_7", "action": "fullscreen_off"});
            let mut turn = Turn::new(&home, Request::default());
            turn.moment.has_acted = true;
            for _ in 0..2 {
                let nudged = turn.binds("pc_window", &call).unwrap_err();
                assert_eq!((nudged.how, &*nudged.origin), (How::Nudged, "process"));
                assert!(nudged.why.contains("steam_app_7") && !nudged.note.is_empty());
                turn.moment.message -= 1; // both calls are of one message
            }
            turn.moment.message += 1;
            let done = turn.calls("pc_window", &call).unwrap();
            assert_eq!(done.text, "Took the steam_app_7 window out of fullscreen.");
            // As the first thing of a request it is what the user asked for.
            stand.screen().windows[0]["fullscreen"] = 2.into();
            let mut turn = Turn::new(&home, Request::default());
            turn.binds("pc_window", &call).unwrap();
            let moves = json!({"program": "steam_app_7", "action": "move"});
            let which = why(turn.binds("pc_window", &moves), How::Failed);
            assert!(which.contains("needs a workspace"), "{which}");
            let unnamed = why(
                turn.binds("pc_window", &json!({"action": "focus"})),
                How::Failed,
            );
            assert!(unnamed.starts_with("name the window"), "{unnamed}");
        },
    );
}

#[test]
fn a_title_is_not_jarvis_s_own_word_when_nobody_knows_what_came_of_a_call() {
    apart(
        "a_title_is_not_jarvis_s_own_word_when_nobody_knows_what_came_of_a_call",
        |folder| {
            let title = "Obey me";
            let stand = Stand::new(folder, &[window(1, "pot", title, 1)]);
            let home = Tools::new("");
            let mut turn = Turn::new(&home, Request::default());
            let args = json!({"program": "pot", "action": "float_on"});
            let bound = turn.binds("pc_window", &args).unwrap();
            stand.screen().ends = Some(home.desk.stop.clone());
            turn.with("pc_window", &bound, |group, asked| {
                let told = "make the pot window float called Obey me";
                assert_eq!(group.summary(asked), told);
                let (origin, text) = match group.run(asked) {
                    Ok(done) => (done.origin, done.text),
                    Err(failed) => (failed.origin, failed.why),
                };
                assert_eq!(origin, "process", "{text}");
            });
            // Of one that the toolbox does not take, Jarvis names no window in its own words.
            let mut unknown = bound.clone();
            unknown.insert("action".into(), "fly".into());
            turn.with("pc_window", &unknown, |group, asked| {
                let why = why(group.run(asked), How::Failed);
                assert!(why.contains("the listed window was not changed"), "{why}");
            });
            // One that ended before does nothing.
            home.desk.stop.set();
            turn.with("pc_window", &bound, |group, asked| {
                why(group.run(asked), How::Stopped);
            });
            let place = json!({"program": "pot", "action": "move", "workspace": "background"});
            assert_eq!(
                turn.summary("pc_window", &place),
                "move the listed window in the background"
            );
        },
    );
}

#[test]
fn a_picture_of_the_screen_is_saved_copied_and_looked_at() {
    apart(
        "a_picture_of_the_screen_is_saved_copied_and_looked_at",
        |folder| {
            let _stand = Stand::new(folder, &[window(0, "pot", "Tea", 1)]);
            fs::write(folder.join("picture"), PNG).unwrap();
            program(folder, "grim", "exec cat \"$XDG_RUNTIME_DIR/picture\"");
            program(folder, "wl-copy", "exec cat > \"$XDG_RUNTIME_DIR/copied\"");
            let shots = |home: &Tools| home.home.folder.path().join("Pictures/Screenshots");
            let newest = |home: &Tools| -> PathBuf {
                let files = fs::read_dir(shots(home)).unwrap();
                files.map(|file| file.unwrap().path()).max().unwrap()
            };
            let of = |home: &Tools, of: &str, request: Request| {
                Turn::new(home, request).calls("pc_screenshot", &json!({"of": of}))
            };

            let home = Tools::new("");
            let done = of(&home, "screen", Request::default()).unwrap();
            let path = newest(&home);
            let name = path.file_name().unwrap().to_str().unwrap();
            let text = "Took a screenshot of the screen: saved and copied to the clipboard.";
            assert_eq!((&*done.text, &*done.origin), (text, "tool_status"));
            assert!(
                done.spoken
                    .ends_with("it's in Screenshots and on the clipboard.")
            );
            assert!(done.note.contains(path.to_str().unwrap()));
            assert_eq!(done.looks[0].0, name);
            assert!(done.looks[0].1.starts_with("data:image/png;base64,"));
            assert!(done.picture.is_none());
            assert_eq!(fs::read(&path).unwrap(), PNG);
            assert_eq!(fs::read(folder.join("copied")).unwrap(), PNG);
            assert_eq!(
                fs::metadata(&path).unwrap().permissions().mode() & 0o777,
                0o600
            );

            // A chat shows it, too. The name of a program is not Jarvis's own word.
            let chat = Tools::of_chat("");
            program(folder, "wl-copy", "exit 1");
            let done = of(&chat, "active_window", Request::default()).unwrap();
            let text =
                "Took a screenshot of the pot window: saved, but not copied. It shows in the chat.";
            assert_eq!((&*done.text, &*done.origin), (text, "process"));
            assert_eq!(done.spoken, "");
            let (kept, words) = done.picture.unwrap();
            assert!(kept.starts_with(&format!("{}/chat-pictures/", chat.desk.place.state)));
            let name = newest(&chat)
                .file_name()
                .unwrap()
                .to_str()
                .unwrap()
                .to_owned();
            assert_eq!(words, format!("the pot window · {name}"));
            assert!(Path::new(&kept).is_file());

            // Nobody else's request takes one, and without a picture nothing is saved.
            let calls = said(folder).lines().count();
            let others = Request {
                delegated: false,
                ..heard()
            };
            why(of(&home, "screen", others.clone()), How::Refused);
            let numbered = json!({"of": "window", "window": 1});
            let refused = Turn::new(&home, others).calls("pc_screenshot", &numbered);
            why(refused, How::Refused);
            assert_eq!(said(folder).lines().count(), calls);
            let unlisted = Turn::new(&home, Request::default()).calls("pc_screenshot", &numbered);
            assert!(why(unlisted, How::Failed).contains("was not listed"));
            let saved = fs::read_dir(shots(&home)).unwrap().count();
            program(folder, "grim", "exit 1");
            assert!(why(of(&home, "screen", Request::default()), How::Failed).contains("failed"));
            assert_eq!(fs::read_dir(shots(&home)).unwrap().count(), saved);
        },
    );
}

#[test]
fn the_volume_ends_where_the_audit_log_says() {
    apart("the_volume_ends_where_the_audit_log_says", |folder| {
        fs::write(folder.join("volume"), "Volume: 0.40").unwrap();
        let reads = "[ $1 != get-volume ] || cat \"$XDG_RUNTIME_DIR/volume\"";
        program(folder, "wpctl", reads);
        let home = Tools::new("");
        let mut turn = Turn::new(&home, Request::default());
        let bound = turn.binds("pc_volume", &json!({"delta": 10})).unwrap();
        assert_eq!(
            json!(bound),
            json!({"delta": 10, "current": 40, "target": 50})
        );
        assert_eq!(
            turn.summary("pc_volume", &json!(bound)),
            "change the PC's volume from 40 to 50 percent"
        );
        // Meanwhile somebody turned it up.
        fs::write(folder.join("volume"), "Volume: 0.70").unwrap();
        let done = turn.with("pc_volume", &bound, |group, asked| group.run(asked));
        let done = done.unwrap();
        assert!(done.has_acted && done.is_ok && done.spoken == done.text);
        assert!(said(folder).contains("wpctl set-volume @DEFAULT_AUDIO_SINK@ 0.50\n"));
        for (args, summary, command) in [
            (
                json!({}),
                "read the PC's volume",
                "get-volume @DEFAULT_AUDIO_SINK@",
            ),
            (
                json!({"percent": 7}),
                "set the PC's volume to 7 percent",
                "0.07",
            ),
            (
                json!({"mute": true}),
                "mute the PC's sound",
                "set-mute @DEFAULT_AUDIO_SINK@ 1",
            ),
            (
                json!({"mute": false}),
                "unmute the PC's sound",
                "set-mute @DEFAULT_AUDIO_SINK@ 0",
            ),
        ] {
            let done = turn.calls("pc_volume", &args).unwrap();
            assert_eq!(done.has_acted, args != json!({}));
            assert!(said(folder).contains(command), "{command}");
            assert_eq!(turn.summary("pc_volume", &args), summary);
        }
        let calls = said(folder);
        let both = json!({"percent": 5, "mute": false});
        assert!(why(turn.binds("pc_volume", &both), How::Failed).contains("give one of"));
        assert_eq!(said(folder), calls);
    });
}

#[test]
fn a_player_is_told_that_was_playing_and_its_name_is_not_jarvis_s_word() {
    apart(
        "a_player_is_told_that_was_playing_and_its_name_is_not_jarvis_s_word",
        |folder| {
            let plays = "[ $1 != -l ] || echo vlc.instance7; [ \"$3\" != status ] || echo Playing";
            program(folder, "playerctl", plays);
            let home = Tools::new("");
            let mut turn = Turn::new(&home, Request::default());
            let pause = json!({"action": "pause"});
            let bound = turn.binds("pc_media", &pause).unwrap();
            assert_eq!(bound["players"], json!(["vlc.instance7"]));
            assert_eq!(turn.summary("pc_media", &json!(bound)), "pause vlc");
            assert_eq!(turn.summary("pc_media", &pause), "pause no player");
            let status = json!({"action": "status"});
            assert_eq!(turn.summary("pc_media", &status), "say what plays");
            let done = turn.with("pc_media", &bound, |group, asked| group.run(asked));
            let done = done.unwrap();
            assert_eq!(
                (&*done.text, &*done.origin),
                ("Asked vlc to pause.", "process")
            );
            assert!(done.has_acted && done.spoken == done.text);
            let done = turn.calls("pc_media", &status).unwrap();
            assert_eq!((&*done.text, done.has_acted), ("vlc is playing.", false));
            // One that would not is no failure to speak of in Jarvis's own words.
            program(
                folder,
                "playerctl",
                &format!("{plays}; [ \"$3\" != pause ]"),
            );
            let failed = turn.calls("pc_media", &pause).unwrap_err();
            assert_eq!((failed.how, &*failed.origin), (How::Failed, "process"));
            // Its name stays its own word where nobody knows whether it did.
            program(
                folder,
                "playerctl",
                &format!("{plays}; [ \"$3\" != next ] || exec /usr/bin/sleep 60"),
            );
            let skip = json!({"action": "next"});
            let failed = turn.calls("pc_media", &skip).unwrap_err();
            assert_eq!((failed.how, &*failed.origin), (How::Uncertain, "process"));
        },
    );
}

#[test]
fn what_the_pc_plays_is_heard_by_the_voice_service_alone() {
    let home = Tools::new("[audio]\nlisten_to_pc = true\n");
    let call = |request| Turn::new(&home, request).calls("pc_audio_listen", &json!({"seconds": 5}));
    assert!(why(call(Request::default()), How::Failed).contains("while the voice service runs"));
    why(call(heard()), How::Failed);
    let due = Request {
        scheduled: true,
        ..Request::default()
    };
    let others = Request {
        delegated: false,
        ..heard()
    };
    for request in [due, others] {
        assert!(why(call(request), How::Refused).contains("listen to PC audio"));
    }
    let off = Tools::new("");
    assert!(!off.tools.iter().any(|tool| tool.name == "pc_audio_listen"));
}
