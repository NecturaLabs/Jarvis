//! `pc_screenshot` with a stand-in for Hyprland, `grim` and `wl-copy`: the pictures that Python makes
//! of the shared cases too, whose request may take one, and how a picture is saved.

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

mod common;

use std::{collections::BTreeMap, fs, os::unix::fs::PermissionsExt as _, path::Path};

use common::{Root, cases, hyprland};
use jarvis_tools_desktop::{call, picture::Picture};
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

    fn program(&self, name: &str, script: &str) {
        fs::write(self.at(name), script).unwrap();
        fs::set_permissions(self.at(name), fs::Permissions::from_mode(0o700)).unwrap();
    }

    fn setting(&self) -> Value {
        json!({
            "caller": {"foreign": false, "delegated": false, "sandboxed": false, "noted": ""},
            "socket": self.at("socket"),
            "folder": self.at("saved/here"),
            "environment": {"PATH": self.0.0},
            "largest": 1 << 20,
        })
    }

    fn take(&self, asked: &Value, setting: Value) -> Value {
        let mut asked = asked.clone();
        asked["stamp"] = json!("now");
        call("pc_screenshot", asked, setting).unwrap()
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
        let picture = Picture::read(&saved, u64::MAX).unwrap();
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
