//! Guides listed, written out and read, from the cases Python is held to as well
//! (`contracts/cases/skills.json`, `tests/test_guide_cases.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    fs::{self, Permissions},
    os::unix::fs::{MetadataExt as _, PermissionsExt as _, symlink},
    path::Path,
};

use jarvis_tools_guides::call;
use serde::Deserialize;
use serde_json::{Value, json};
use tempfile::TempDir;

#[derive(Deserialize)]
struct Cases {
    listed: Vec<Listed>,
    prompts: Vec<Prompt>,
    read: Vec<Read>,
    omarchy: Vec<Omarchy>,
}

#[derive(Deserialize)]
struct Listed {
    about: String,
    files: Vec<Made>,
    settings: Value,
    found: Value,
}

#[derive(Deserialize)]
struct Prompt {
    about: String,
    asked: Value,
    text: String,
}

#[derive(Deserialize)]
struct Read {
    about: String,
    part: usize,
    setting: Value,
    said: Value,
}

#[derive(Deserialize)]
struct Omarchy {
    about: String,
    files: Vec<Made>,
    asked: Value,
    room: usize,
    said: Value,
}

/// A file, a folder when it has no text, or a link.
#[derive(Deserialize)]
struct Made {
    path: String,
    text: Option<Text>,
    mode: Option<String>,
    link: Option<String>,
}

/// A text as it is, or in pieces that are each repeated.
#[derive(Deserialize)]
#[serde(untagged)]
enum Text {
    Whole(String),
    Pieces(Vec<(String, usize)>),
}

impl Text {
    fn filled(&self) -> String {
        match self {
            Self::Whole(text) => text.clone(),
            Self::Pieces(pieces) => pieces
                .iter()
                .map(|(one, times)| one.repeat(*times))
                .collect(),
        }
    }
}

fn cases() -> Cases {
    serde_json::from_str(include_str!("../../../contracts/cases/skills.json")).unwrap()
}

fn set_mode(path: &Path, mode: u32) {
    fs::set_permissions(path, Permissions::from_mode(mode)).unwrap();
}

fn write(files: &[Made]) -> TempDir {
    let place = tempfile::tempdir().unwrap();
    for made in files {
        let path = place.path().join(&made.path);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        match (&made.link, &made.text) {
            (Some(link), _) => symlink(place.path().join(link), path).unwrap(),
            (None, Some(text)) => fs::write(path, text.filled()).unwrap(),
            (None, None) => fs::create_dir_all(path).unwrap(),
        }
    }
    make_private(place.path());
    for made in files {
        if let Some(mode) = &made.mode {
            let mode = u32::from_str_radix(mode, 8).unwrap();
            set_mode(&place.path().join(&made.path), mode);
        }
    }
    place
}

/// Whatever rights this computer gives a new file.
fn make_private(folder: &Path) {
    for entry in fs::read_dir(folder).unwrap() {
        let entry = entry.unwrap();
        let kind = entry.file_type().unwrap();
        if kind.is_dir() {
            set_mode(&entry.path(), 0o755);
            make_private(&entry.path());
        } else if kind.is_file() {
            set_mode(&entry.path(), 0o644);
        }
    }
}

fn user(place: &TempDir) -> u32 {
    fs::metadata(place.path()).unwrap().uid()
}

/// What was read as a case says it: the text, the note and the origin, or why it was not read.
fn said(answer: Option<Value>) -> Value {
    let answer = answer.unwrap();
    match answer.get("failed") {
        Some(failed) => failed["text"].clone(),
        None => {
            let read = &answer["done"];
            json!([read["text"], read["note"], read["origin"]])
        }
    }
}

fn rows(guides: &Value, kind: &str) -> Vec<Value> {
    let guides = guides.as_array().unwrap().iter();
    let row = |guide: &Value| {
        let length = guide["body"].as_str().unwrap().chars().count();
        json!([
            guide["name"],
            guide["description"],
            length,
            guide["requires"]
        ])
    };
    guides
        .filter(|guide| guide["kind"] == kind)
        .map(row)
        .collect()
}

fn names(guides: &Value) -> Vec<&str> {
    let guides = guides.as_array().unwrap().iter();
    guides
        .map(|guide| guide["name"].as_str().unwrap())
        .collect()
}

#[test]
fn guides_are_listed_as_the_shared_cases_say() {
    for case in cases().listed {
        let place = write(&case.files);
        let root = place.path();
        let setting = json!({
            "own": root.join("own"),
            "plugins": root.join("plugins"),
            "settings": case.settings,
            "omarchy": {"root": root.join("omarchy"), "owner": user(&place)},
        });
        let all = call("list_guides", json!({}), setting).unwrap()["done"].take();
        let left_out = all["left_out"].as_array().unwrap().iter();
        let left_out: Vec<String> = left_out
            .map(|why| why.as_str().unwrap().replace(root.to_str().unwrap(), ""))
            .collect();
        let plugins = &all["plugins"];
        let omarchy = all["omarchy"]["guides"].as_array().unwrap().iter();
        let omarchy: Vec<Value> = omarchy
            .map(|guide| json!([guide["name"], guide["description"], guide["files"]]))
            .collect();
        let found = json!({
            "own": rows(&all["desktop"], "own"),
            "left_out": left_out,
            "plugins": rows(&plugins["guides"], "plugin"),
            "notes": plugins["notes"],
            "listed": names(&all["desktop"]),
            "always_on": plugins["active"],
            "omarchy": omarchy,
        });
        assert_eq!(found, case.found, "{}", case.about);
        // The web has Jarvis's own and no others, whatever the user has.
        assert_eq!(rows(&all["web"], "shipped").len(), 9);
        assert_eq!(names(&all["web"]).len(), 9);
        let workspace = include_str!("../../../contracts/guides/workspace-web.md");
        assert_eq!(all["web"][0]["body"], workspace);
        assert_ne!(all["desktop"][0]["body"], workspace);
    }
}

#[test]
fn the_prompt_lists_guides_as_the_shared_cases_say() {
    for case in cases().prompts {
        let text = call("guides_prompt", case.asked, json!({})).unwrap();
        assert_eq!(text["done"], case.text, "{}", case.about);
    }
}

#[test]
fn a_guide_is_read_as_the_shared_cases_say() {
    for mut case in cases().read {
        if let Some(body) = case.setting["guide"].get_mut("body") {
            let text: Text = serde_json::from_value(body.take()).unwrap();
            *body = text.filled().into();
        }
        let answer = call("read_skill", json!({"part": case.part}), case.setting);
        assert_eq!(said(answer), case.said, "{}", case.about);
    }
}

#[test]
fn a_file_of_omarchy_is_read_as_the_shared_cases_say() {
    for case in cases().omarchy {
        let place = write(&case.files);
        let mut setting = json!({
            "root": place.path().join("omarchy"),
            "owner": user(&place),
            "listed": [case.asked["file"]],
            "room": case.room,
        });
        let answer = call("os_skill", case.asked.clone(), setting.clone());
        assert_eq!(said(answer), case.said, "{}", case.about);

        // Neither a file that was not listed nor one that is not the system's is read.
        let missing = json!("That Omarchy skill file is not there.");
        setting["owner"] = (user(&place) + 1).into();
        let answer = call("os_skill", case.asked.clone(), setting.clone());
        assert_eq!(said(answer), missing, "{}", case.about);
        setting["owner"] = user(&place).into();
        setting["listed"] = json!([]);
        assert_eq!(said(call("os_skill", case.asked, setting)), missing);
    }
}

/// The model names a file, and a name must never become a way to another folder.
#[test]
fn a_listed_name_that_leads_elsewhere_is_not_read() {
    let place = tempfile::tempdir().unwrap();
    fs::create_dir_all(place.path().join("omarchy/guide")).unwrap();
    fs::write(place.path().join("omarchy/out.md"), "x").unwrap();
    make_private(place.path());
    for file in [
        "guide/../out.md",
        "../omarchy/out.md",
        "guide",
        "/out.md",
        "guide/",
    ] {
        let setting = json!({
            "root": place.path().join("omarchy"), "owner": user(&place), "listed": [file], "room": 900,
        });
        let answer = call("os_skill", json!({"file": file}), setting);
        assert_eq!(said(answer), "That Omarchy skill file is not there.");
    }
}

#[test]
fn a_call_that_cannot_be_read_is_left_to_python() {
    for (name, args) in [
        ("read_skill", json!({"part": -1})),
        ("os_skill", json!({})),
        ("guides_prompt", json!({"web": true})),
        ("list_guides", json!({})),
        ("other", json!({})),
    ] {
        assert!(call(name, args, json!({})).is_none(), "{name}");
    }
}
