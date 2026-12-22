//! `pc_screenshot` with a stand-in for Hyprland, `grim` and `wl-copy`: the pictures that Python makes
//! of the shared cases too, whose request may take one, and how a picture is saved.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

mod common;

use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::PermissionsExt as _,
    path::Path,
    process::Command,
    thread,
    time::{Duration, Instant},
};

use common::{Root, call, cases, hyprland};
use jarvis_tools_desktop::picture::Picture;
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
struct Cases {
    screenshots: Vec<Case>,
    #[serde(default)]
    callers: Vec<(Value, bool)>,
}

#[derive(Deserialize)]
struct Case {
    clients: String,
    monitors: String,
    asked: Value,
    /// PNG files in hexadecimal, by the window or monitor they show, or `screen`.
    pictures: BTreeMap<String, String>,
    answer: Value,
}

const GRIM: &str = r#"#!/bin/sh
echo "$@" >>"${0%/*}/asked"
[ "$1 $2" = "-t png" ] || exit 2
case $3 in -T | -o) name=$4 last=$5 ;; *) name=screen last=$3 ;; esac
[ "$last" = - ] || exit 2
exec /usr/bin/cat "${0%/*}/$name.png"
"#;

/// A time from now, by the clock that also runs while the PC sleeps.
fn later(seconds: f64) -> f64 {
    let now = fs::read_to_string("/proc/uptime").unwrap();
    now.split(' ').next().unwrap().parse::<f64>().unwrap() + seconds
}

const SCREEN: &str = r#"[{"id": 0, "name": "DP-1", "width": 8, "height": 8, "x": 0, "y": 0, "scale": 1,
    "activeWorkspace": {"address": "1"}, "specialWorkspace": {"address": ""}}]"#;

/// So many windows of 4 x 4 on workspace 2, which is not on screen.
fn windows(count: usize) -> String {
    let window = |number: usize| {
        json!({
            "address": format!("0xa{number}"), "stableId": format!("a{number}"), "class": "kitty",
            "mapped": true, "at": [0, 0], "size": [4, 4], "workspace": {"address": "2"},
            "monitor": 0, "pid": number, "focusHistoryID": number,
        })
    };
    Value::from_iter((0..count).map(window)).to_string()
}

/// A desktop with the programs that take and copy a picture.
struct Desk(Root);

impl Desk {
    fn new(clients: &str, monitors: &str) -> Self {
        let desk = Self(Root::new(&BTreeMap::new()));
        desk.program("grim", GRIM);
        desk.program(
            "wl-copy",
            "#!/bin/sh\nexec /usr/bin/cat >\"${0%/*}/copied\"\n",
        );
        hyprland(&desk.at("socket"), clients.to_owned(), monitors.to_owned());
        desk
    }

    /// One whose whole screen is a small picture.
    fn plain() -> Self {
        let desk = Self::new("[]", "[]");
        let picture = Picture::filled(2, 2, [1, 2, 3]).write().unwrap();
        fs::write(desk.at("screen.png"), picture).unwrap();
        desk
    }

    fn at(&self, name: &str) -> std::path::PathBuf {
        self.0.0.join(name)
    }

    /// Written by another process: a program that another test starts would hold a file that this one
    /// writes, and nothing runs a file that is open to be written.
    fn program(&self, name: &str, script: &str) {
        let text = self.at("script");
        fs::write(&text, script).unwrap();
        let mut install = Command::new("/usr/bin/install");
        install.args(["-m", "700"]).args([&text, &self.at(name)]);
        assert!(install.status().unwrap().success());
    }

    fn setting(&self) -> Value {
        json!({
            "caller": {"foreign": false, "delegated": false, "sandboxed": false, "noted": ""},
            "socket": self.at("socket"),
            "folder": self.at("saved/here"),
            "environment": {"PATH": self.0.0},
            "largest": 1 << 20,
            "until": later(60.0),
        })
    }

    fn take(&self, asked: &Value, setting: Value) -> Value {
        let mut asked = asked.clone();
        asked["stamp"] = json!("now");
        call("pc_screenshot", asked, setting).unwrap()
    }

    /// One with windows on workspace 2, each of which `grim` has a picture of.
    fn hidden(clients: &str, monitors: &str) -> Self {
        let desk = Self::new(clients, monitors);
        let picture = Picture::filled(4, 4, [1, 2, 3]).write().unwrap();
        for number in 0..9 {
            fs::write(desk.at(&format!("a{number}.png")), &picture).unwrap();
        }
        desk
    }

    fn workspace(&self, setting: Value, is_stopped: &dyn Fn() -> bool) -> Value {
        let asked = json!({"of": "workspace", "workspace": "2", "stamp": "now"});
        jarvis_tools_desktop::call("pc_screenshot", asked, setting, is_stopped).unwrap()
    }

    /// How often `grim` was started.
    fn captures(&self) -> usize {
        fs::read_to_string(self.at("asked")).map_or(0, |asked| asked.lines().count())
    }

    fn has_nothing(&self) -> bool {
        !self.at("saved").exists() && !self.at("copied").exists()
    }

    fn screen(&self) -> Value {
        self.take(&json!({"of": "screen"}), self.setting())
    }
}

fn bytes(hex: &str) -> Vec<u8> {
    let pairs = hex.as_bytes().chunks(2);
    pairs
        .map(|pair| u8::from_str_radix(str::from_utf8(pair).unwrap(), 16).unwrap())
        .collect()
}

#[test]
fn pictures_are_those_of_the_cases() {
    for case in cases::<Cases>().screenshots {
        let desk = Desk::new(&case.clients, &case.monitors);
        for (name, picture) in &case.pictures {
            fs::write(desk.at(&format!("{name}.png")), bytes(picture)).unwrap();
        }
        let said = desk.take(&case.asked, desk.setting());
        let about = format!("{} {} {}", case.asked, case.clients, case.monitors);
        if let Some(why) = case.answer["failed"].as_str() {
            assert_eq!(said["failed"]["text"], why, "{about}");
            assert!(!desk.at("saved/here").exists(), "{about}");
            continue;
        }
        let done = &said["done"];
        assert_eq!(done["what"], case.answer["what"], "{said} {about}");
        let saved = fs::read(done["path"].as_str().unwrap()).unwrap();
        assert_eq!(done["copied"], true);
        assert!(saved == fs::read(desk.at("copied")).unwrap());
        let picture = Picture::read(&saved, |_, _| true).unwrap();
        assert_eq!(json!([picture.width, picture.height]), case.answer["size"]);
        let expected = bytes(case.answer["pixels"].as_str().unwrap());
        let wrong = picture
            .pixels
            .iter()
            .zip(&expected)
            .position(|(a, b)| a != b);
        assert_eq!(wrong, None, "{about}");
        assert_eq!(picture.pixels.len(), expected.len());
    }
}

/// The program refuses by itself, whatever Python let through.
#[test]
fn only_those_who_may_get_a_picture() {
    let desk = Desk::plain();
    let mut callers = cases::<Cases>().callers;
    callers.push((Value::Null, false));
    for (caller, may) in callers {
        let _ = fs::remove_file(desk.at("asked"));
        let mut setting = desk.setting();
        setting["caller"] = caller.clone();
        let said = desk.take(&json!({"of": "screen"}), setting);
        assert_eq!(said["done"].is_object(), may, "{caller}: {said}");
        assert_eq!(
            said["failed"]["kind"] == "refused",
            !may,
            "{caller}: {said}"
        );
        assert_eq!(desk.at("asked").exists(), may, "{caller}");
    }
    let mut setting = desk.setting();
    setting.as_object_mut().unwrap().remove("caller");
    let said = desk.take(&json!({"of": "screen"}), setting);
    assert_eq!(said["failed"]["kind"], "refused");
}

#[test]
fn a_picture_is_the_users_alone_and_replaces_nothing() {
    let desk = Desk::plain();
    let folder = desk.at("saved/here");
    fs::create_dir_all(&folder).unwrap();
    fs::write(folder.join("screenshot-now.png"), "old").unwrap();
    std::os::unix::fs::symlink("/nonexistent/x", folder.join("screenshot-now-2.png")).unwrap();
    let said = desk.screen();
    let path = folder.join("screenshot-now-3.png");
    assert_eq!(said["done"]["path"], json!(path), "{said}");
    let mode = fs::metadata(&path).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
    assert_eq!(fs::read(folder.join("screenshot-now.png")).unwrap(), b"old");
    for number in 4..=99 {
        fs::write(folder.join(format!("screenshot-now-{number}.png")), "").unwrap();
    }
    let said = desk.screen();
    assert_eq!(
        said["failed"]["text"],
        "too many screenshots were taken this second."
    );
}

fn fails(said: &Value, why: &str) {
    let text = said["failed"]["text"].as_str().unwrap();
    assert!(text.contains(why), "{text}");
}

#[test]
fn what_goes_wrong_is_said_and_nothing_is_saved() {
    let desk = Desk::plain();
    let mut setting = desk.setting();
    setting["largest"] = json!(10);
    fails(
        &desk.take(&json!({"of": "screen"}), setting),
        "too large to keep",
    );
    // More pixels than a picture may have: only its head is read.
    let mut wide = Picture::filled(1, 1, [0; 3]).write().unwrap();
    let mut head = b"IHDR".to_vec();
    head.extend([0, 0, 0x40, 0, 0, 0, 0x40, 0, 8, 2, 0, 0, 0]); // 16384 x 16384
    let sum = crc(&head);
    wide.splice(12..33, head.into_iter().chain(sum.to_be_bytes()));
    fs::write(desk.at("screen.png"), wide).unwrap();
    fails(&desk.screen(), "too large to keep");
    fs::write(desk.at("screen.png"), "").unwrap();
    fails(&desk.screen(), "the capture failed");
    desk.program("grim", "#!/bin/sh\necho no picture\n");
    fails(&desk.screen(), "could not be read");
    fs::remove_file(desk.at("grim")).unwrap();
    fails(&desk.screen(), "is not installed");
    assert!(!desk.at("saved").exists());
    assert!(!desk.at("copied").exists());
}

#[test]
fn a_folder_that_cannot_be_written_is_said() {
    let desk = Desk::plain();
    fs::write(desk.at("saved"), "a file").unwrap();
    fails(&desk.screen(), "could not be saved");
}

#[test]
fn a_picture_that_is_not_copied_is_saved_all_the_same() {
    let desk = Desk::plain();
    desk.program("wl-copy", "#!/bin/sh\nexit 1\n");
    assert_eq!(desk.screen()["done"]["copied"], false);
    fs::remove_file(desk.at("wl-copy")).unwrap();
    let said = desk.screen();
    assert_eq!(said["done"]["copied"], false);
    assert!(Path::new(said["done"]["path"].as_str().unwrap()).exists());
}

/// The sum at the end of a part of a PNG.
fn crc(data: &[u8]) -> u32 {
    let turned = data.iter().fold(u32::MAX, |sum, byte| {
        (0..8).fold(sum ^ u32::from(*byte), |sum, _| {
            (sum >> 1) ^ (0xEDB8_8320 & (sum & 1).wrapping_neg())
        })
    });
    !turned
}

/// Hyprland gives an address again: what is there now may be another program's.
#[test]
fn a_window_that_is_another_one_now_is_not_taken() {
    let desk = Desk::hidden(&windows(1), SCREEN);
    let take =
        |window: Value| desk.take(&json!({"of": "window", "window": window}), desk.setting());
    for other in [
        json!(["0xa0", "a0", "kitty", 7]),
        json!(["0xa0", "b0", "kitty", 0]),
        json!(["0xa0", "a0", "firefox", 0]),
        json!(["0xb0", "a0", "kitty", 0]),
    ] {
        fails(&take(other), "is no longer open");
    }
    assert_eq!(desk.captures(), 0);
    assert!(desk.has_nothing());
    assert!(take(json!(["0xa0", "a0", "kitty", 0]))["done"].is_object());
}

#[test]
fn a_workspace_that_is_too_large_is_not_made() {
    let screen = |size: &str| SCREEN.replace(r#""width": 8, "height": 8"#, size);
    // More pixels than a picture may have, a side that is too long, and sizes whose product wraps.
    for (width, height) in [(8000_u64, 8000_u64), (40_000, 1), (1 << 32, 1 << 32)] {
        let size = format!(r#""width": {width}, "height": {height}"#);
        let desk = Desk::hidden(&windows(1), &screen(&size));
        fails(
            &desk.workspace(desk.setting(), &|| false),
            "too large to keep",
        );
        assert_eq!(desk.captures(), 0);
        let window = windows(1).replace("[4,4]", &format!("[{width},{height}]"));
        let desk = Desk::hidden(&window, SCREEN);
        fails(
            &desk.workspace(desk.setting(), &|| false),
            "too large to keep",
        );
        assert!(desk.has_nothing());
    }
}

const SLOW: &str = r#"#!/bin/sh
echo "$@" >>"${0%/*}/asked"
/usr/bin/sleep 0.3
exec /usr/bin/cat "${0%/*}/$4.png"
"#;

#[test]
fn a_picture_that_nobody_wants_any_more_is_not_saved() {
    let desk = Desk::hidden(&windows(7), SCREEN);
    desk.program("grim", SLOW);
    let said = desk.workspace(desk.setting(), &|| desk.captures() == 3);
    assert_eq!(said["failed"]["kind"], "stopped", "{said}");
    assert_eq!(desk.captures(), 3);
    assert!(desk.has_nothing());
}

/// Seven windows of 0.3 seconds each, and one second for all of them.
#[test]
fn a_picture_that_takes_too_long_is_not_saved() {
    let desk = Desk::hidden(&windows(7), SCREEN);
    desk.program("grim", SLOW);
    let mut setting = desk.setting();
    setting["until"] = json!(later(1.0));
    fails(&desk.workspace(setting, &|| false), "it took too long");
    assert!((2..7).contains(&desk.captures()), "{}", desk.captures());
    assert!(desk.has_nothing());
}

/// A call that lay unread until nobody waited for it, that does not say until when, or that nobody wants.
#[test]
fn a_picture_that_comes_too_late_is_not_begun() {
    let desk = Desk::plain();
    let mut setting = desk.setting();
    setting["until"] = json!(later(-1.0));
    fails(
        &desk.take(&json!({"of": "screen"}), setting.clone()),
        "it took too long",
    );
    setting.as_object_mut().unwrap().remove("until");
    fails(
        &desk.take(&json!({"of": "screen"}), setting),
        "it took too long",
    );
    let asked = json!({"of": "screen", "stamp": "now"});
    let said = jarvis_tools_desktop::call("pc_screenshot", asked, desk.setting(), &|| true);
    assert_eq!(said.unwrap()["failed"]["kind"], "stopped");
    assert_eq!(desk.captures(), 0);
    assert!(desk.has_nothing());
}

/// The capture went well, and by then it was too late, or nobody wanted it.
#[test]
fn a_picture_that_was_taken_too_late_is_not_saved() {
    let desk = Desk::plain();
    let mut setting = desk.setting();
    setting["until"] = json!(later(2.0));
    let goes_by = || {
        if desk.captures() == 1 {
            thread::sleep(Duration::from_secs(3));
        }
        false
    };
    let asked = json!({"of": "screen", "stamp": "now"});
    let take = |setting, is_stopped| {
        jarvis_tools_desktop::call("pc_screenshot", asked.clone(), setting, is_stopped).unwrap()
    };
    fails(&take(setting, &goes_by), "it took too long");
    assert!(desk.has_nothing());

    let desk = Desk::plain();
    let said = take(desk.setting(), &|| desk.captures() == 1);
    assert_eq!(said["failed"]["kind"], "stopped", "{said}");
    assert!(desk.has_nothing());
}

/// One capture has no more time than the whole call.
#[test]
fn a_capture_that_hangs_is_given_up_when_the_time_is_over() {
    let desk = Desk::plain();
    desk.program("grim", "#!/bin/sh\nexec /usr/bin/sleep 60\n");
    let mut setting = desk.setting();
    setting["until"] = json!(later(1.0));
    let start = Instant::now();
    fails(
        &desk.take(&json!({"of": "screen"}), setting),
        "it took too long",
    );
    assert!(start.elapsed() < Duration::from_secs(8)); // of the ten that one capture has
    assert!(desk.has_nothing());
}

/// It is there, so it is named, and nothing more is begun.
#[test]
fn a_picture_that_is_not_wanted_once_it_was_saved_is_named_and_not_copied() {
    let desk = Desk::plain();
    let is_stopped = || desk.at("saved/here/screenshot-now.png").exists();
    let asked = json!({"of": "screen", "stamp": "now"});
    let said =
        jarvis_tools_desktop::call("pc_screenshot", asked, desk.setting(), &is_stopped).unwrap();
    assert_eq!(said["done"]["copied"], false, "{said}");
    assert!(!desk.at("copied").exists());
}

#[test]
fn a_capture_that_hangs_is_given_up_after_ten_seconds() {
    let desk = Desk::plain();
    desk.program("grim", "#!/bin/sh\nexec /usr/bin/sleep 60\n");
    let start = Instant::now();
    fails(&desk.screen(), "the capture took longer than 10 seconds");
    let seconds = start.elapsed().as_secs();
    assert!((10..20).contains(&seconds), "{seconds}");
    assert!(desk.has_nothing());
}
