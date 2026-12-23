//! The tools as `contracts/cases/artifact_tools.json` has them, which Python is held to as well
//! (`tests/test_artifact_tool_cases.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    collections::BTreeMap,
    env,
    fs::{self, Permissions},
    os::unix::fs::{PermissionsExt as _, symlink},
    path::{Path, PathBuf},
    process,
    sync::atomic::{AtomicUsize, Ordering},
    time::Duration,
};

use jarvis_system::{scope::Stop, until::Until};
use jarvis_tools_artifacts::call;
use serde::Deserialize;
use serde_json::{Map, Value, json};

const MINUTE: Duration = Duration::from_secs(60);

const CASES: &str = include_str!("../../../contracts/cases/artifact_tools.json");

#[derive(Deserialize)]
struct Case {
    about: String,
    room: Option<usize>,
    /// The page whose length is `{size}` in what is said: that may change with its design.
    #[serde(default)]
    page: String,
    #[serde(default)]
    before: Vec<Vec<String>>,
    steps: Vec<Step>,
    #[serde(default)]
    after: BTreeMap<String, Option<String>>,
}

#[derive(Deserialize)]
struct Step {
    /// Another chat goes on, which has seen nothing.
    #[serde(default)]
    again: bool,
    #[serde(default)]
    tool: String,
    #[serde(default)]
    args: Map<String, Value>,
    /// The answer never reached the model.
    #[serde(default)]
    lost: bool,
    says: Option<Value>,
}

/// A workspace that goes when the test ends.
struct Place(PathBuf);

impl Place {
    fn new() -> Self {
        static MADE: AtomicUsize = AtomicUsize::new(0);
        let number = MADE.fetch_add(1, Ordering::Relaxed);
        let name = format!("jarvis-artifacts-{}-{number}", process::id());
        let path = env::temp_dir().canonicalize().unwrap().join(name);
        fs::create_dir(&path).unwrap();
        Self(path)
    }

    fn at(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }

    fn put(&self, name: &str, text: impl AsRef<[u8]>) -> PathBuf {
        let path = self.at(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, text).unwrap();
        path
    }

    fn lay(&self, what: &[String]) {
        let path = self.at(&what[1]);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        match (&*what[0], what.get(2), what.get(3)) {
            ("file", Some(text), Some(times)) => {
                fs::write(path, text.repeat(times.parse().unwrap())).unwrap();
            }
            ("file", Some(text), None) => fs::write(path, text).unwrap(),
            ("bytes", Some(hex), _) => {
                let byte = |at| u8::from_str_radix(&hex[at..at + 2], 16).unwrap();
                fs::write(
                    path,
                    (0..hex.len()).step_by(2).map(byte).collect::<Vec<_>>(),
                )
                .unwrap();
            }
            ("folder", ..) => fs::create_dir(path).unwrap(),
            ("link", Some(to), _) => symlink(to, path).unwrap(),
            ("same", Some(to), _) => fs::hard_link(self.at(to), path).unwrap(),
            other => panic!("{other:?}"),
        }
    }

    fn names(&self, folder: &str) -> Vec<String> {
        let found = fs::read_dir(self.at(folder)).unwrap();
        found
            .map(|entry| entry.unwrap().file_name().into_string().unwrap())
            .collect()
    }
}

impl Drop for Place {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Plays the caller, which keeps what the model was shown.
struct Caller<'a> {
    place: &'a Place,
    room: usize,
    known: BTreeMap<String, Value>,
    until: Until,
    stop: Stop,
}

impl<'a> Caller<'a> {
    fn new(place: &'a Place, room: usize) -> Self {
        Self {
            place,
            room,
            known: BTreeMap::new(),
            until: Until::after(MINUTE),
            stop: Stop::default(),
        }
    }

    fn ask(&self, name: &str, args: &Map<String, Value>) -> Value {
        let known = args.get("path").and_then(Value::as_str);
        let known = known.and_then(|path| self.known.get(path));
        let setting = json!({
            "workspace": self.place.0, "room": self.room, "known": known, "until": self.until,
        });
        call(name, args.clone().into(), setting, &self.stop).unwrap()
    }

    /// What the call does, after the page of a report was built for it.
    fn step(&mut self, tool: &str, args: &Map<String, Value>, lost: bool) -> Value {
        let mut args = args.clone();
        let build = match tool {
            "artifact_create" => "artifact_made",
            "artifact_update" => "artifact_changed",
            _ => "",
        };
        if !build.is_empty() {
            let built = self.ask(build, &args);
            if built.get("failed").is_some() {
                return built;
            }
            let built = &built["done"];
            if built.get("content").is_some() {
                let path = built.get("path").or_else(|| args.get("path")).unwrap();
                let known = built["known"].as_array().unwrap().iter();
                let parts: Vec<_> = known.map(|name| json!([name, 0])).collect();
                self.known.insert(
                    path.as_str().unwrap().to_owned(),
                    json!({"version": built["version"], "parts": parts}),
                );
                for name in ["content", "built"] {
                    if let Some(value) = built.get(name) {
                        args.insert(name.to_owned(), value.clone());
                    }
                }
            }
        }
        let said = self.ask(tool, &args);
        if let Some(got) = said["done"].get("got")
            && !lost
        {
            let path = args["path"].as_str().unwrap().to_owned();
            let version = &said["done"]["version"];
            let known = self.known.entry(path).or_default();
            if known["version"] != *version {
                *known = json!({"version": version, "parts": []});
            }
            let parts = known["parts"].as_array_mut().unwrap();
            parts.extend(got.as_array().unwrap().clone());
        }
        said
    }
}

/// What the model is told of it, in the form of the cases.
fn told(said: &Value) -> Value {
    let mut told = Map::new();
    if let Some(failed) = said.get("failed") {
        told.insert("fails".into(), failed["text"].clone());
        if failed["kind"] == "incomplete" {
            told.insert("again".into(), true.into());
        }
        return told.into();
    }
    told.insert("text".into(), said["done"]["text"].clone());
    if let Some(note) = said["done"].get("note").filter(|note| *note != "") {
        told.insert("note".into(), note.clone());
    }
    told.into()
}

#[test]
fn the_tools_answer_as_the_cases_say() {
    let cases: Vec<Case> = serde_json::from_str(CASES).unwrap();
    for case in cases {
        let place = Place::new();
        for what in &case.before {
            place.lay(what);
        }
        let room = case.room.unwrap_or(5000);
        let mut caller = Caller::new(&place, room);
        for step in &case.steps {
            if step.again {
                caller = Caller::new(&place, room);
                continue;
            }
            let said = told(&caller.step(&step.tool, &step.args, step.lost));
            let mut wanted = step.says.clone().unwrap().to_string();
            if let Ok(page) = fs::metadata(place.at(&case.page)) {
                let (thousands, rest) = (page.len() / 1000, page.len() % 1000);
                wanted = wanted.replace("{size}", &format!("{thousands},{rest:03}"));
            }
            let wanted: Value = serde_json::from_str(&wanted).unwrap();
            assert_eq!(
                said, wanted,
                "{}: {} {:?}",
                case.about, step.tool, step.args
            );
        }
        for (name, text) in &case.after {
            let found = fs::read_to_string(place.at(name)).ok();
            assert_eq!(&found, text, "{}: {name}", case.about);
        }
    }
}

fn args(value: Value) -> Map<String, Value> {
    value.as_object().unwrap().clone()
}

fn report() -> Map<String, Value> {
    args(json!({
        "title": "Tide", "category": "notes", "kind": "report",
        "sections": [{"name": "Answer", "icon": "summary", "content": "High at noon."}],
    }))
}

/// Also when the page is built already, and when the new file is on the disk already.
#[test]
fn a_call_that_is_late_or_stopped_changes_nothing() {
    let place = Place::new();
    let path = place.put("artifacts/notes/a.md", "old");
    let mut late = Caller::new(&place, 5000);
    late.until = Until::default();
    let mut stopped = Caller::new(&place, 5000);
    stopped.stop.set();
    for caller in [&mut late, &mut stopped] {
        for (tool, given) in [
            ("artifact_create", report()),
            (
                "artifact_create",
                args(json!({"title": "b", "category": "code", "kind": "code", "content": "x"})),
            ),
            (
                "artifact_update",
                args(json!({"path": "artifacts/notes/a.md", "content": "new"})),
            ),
            (
                "artifact_delete",
                args(json!({"path": "artifacts/notes/a.md"})),
            ),
        ] {
            let said = caller.step(tool, &given, false);
            let text = said["failed"]["text"].as_str().unwrap();
            assert!(text.contains("came too late"), "{tool}: {text}");
        }
    }
    assert_eq!(fs::read_to_string(path).unwrap(), "old");
    assert_eq!(place.names("artifacts/notes"), ["a.md"]);
    assert_eq!(place.names("artifacts"), ["notes"]);
}

#[test]
fn what_is_said_to_be_known_counts_only_for_the_page_that_is_there() {
    let place = Place::new();
    let mut caller = Caller::new(&place, 5000);
    caller.step("artifact_create", &report(), false);
    let path = "artifacts/notes/tide.html";
    let change = args(json!({"path": path, "status": "x"}));
    let good = caller.known[path].clone();
    let version = &good["version"];
    for odd in [
        json!(null),
        json!("all"),
        json!({}),
        json!({"version": version}),
        json!({"version": "", "parts": [["", 0]]}),
        json!({"version": "0".repeat(64), "parts": [["", 0], ["Answer", 0]]}),
        json!({"version": version, "parts": [["Answer", 0]]}),
        json!({"version": version, "parts": [["", 7]]}),
        json!({"version": version, "parts": [["", "0"]]}),
        json!({"version": version, "parts": [["", -1]]}),
        json!({"version": version, "parts": [[""]]}),
    ] {
        caller.known.insert(path.to_owned(), odd.clone());
        let said = caller.ask("artifact_changed", &change);
        assert_eq!(said["failed"]["kind"], "incomplete", "{odd}");
    }
    caller.known.insert(path.to_owned(), good.clone());
    // What the model writes beside its change is not what it was shown.
    let mut more = change.clone();
    more.insert(
        "known".into(),
        json!({"version": version, "parts": [["", 0]]}),
    );
    assert!(caller.ask("artifact_changed", &more).get("done").is_some());
    caller.known.clear();
    let said = caller.ask("artifact_changed", &more);
    assert_eq!(said["failed"]["kind"], "incomplete");
}

#[test]
fn a_page_that_changed_since_it_was_built_from_stays() {
    let place = Place::new();
    let mut caller = Caller::new(&place, 5000);
    caller.step("artifact_create", &report(), false);
    let path = "artifacts/notes/tide.html";
    let mut change = args(json!({"path": path, "status": "x"}));
    let built = caller.ask("artifact_changed", &change);
    fs::write(place.at(path), "by hand").unwrap();
    for name in ["content", "built"] {
        change.insert(name.into(), built["done"][name].clone());
    }
    let said = caller.ask("artifact_update", &change);
    let text = said["failed"]["text"].as_str().unwrap();
    assert!(text.contains("changed meanwhile"), "{text}");
    assert_eq!(fs::read_to_string(place.at(path)).unwrap(), "by hand");
}

#[test]
fn a_new_file_is_private_and_a_changed_one_keeps_its_rights() {
    let place = Place::new();
    let mut caller = Caller::new(&place, 5000);
    caller.step("artifact_create", &report(), false);
    let rights = |name: &str| fs::metadata(place.at(name)).unwrap().permissions().mode() & 0o777;
    assert_eq!(rights("artifacts/notes/tide.html"), 0o600);
    let path = place.put("artifacts/notes/a.md", "old");
    fs::set_permissions(&path, Permissions::from_mode(0o754)).unwrap();
    let change = args(json!({"path": "artifacts/notes/a.md", "content": "new"}));
    assert!(
        caller
            .step("artifact_update", &change, false)
            .get("done")
            .is_some()
    );
    assert_eq!(rights("artifacts/notes/a.md"), 0o644);
}

#[test]
fn a_workspace_behind_a_link_is_not_used() {
    let place = Place::new();
    place.put("away/artifacts/notes/a.md", "x");
    for (link, workspace) in [("w", "w"), ("up", "up/inner")] {
        fs::create_dir_all(place.at("away/inner")).unwrap();
        symlink(place.at("away"), place.at(link)).unwrap();
        let setting = json!({
            "workspace": place.at(workspace), "room": 5000, "until": Until::after(MINUTE),
        });
        for (tool, given) in [
            (
                "artifact_create",
                json!({"title": "a", "category": "code", "kind": "code", "content": "x"}),
            ),
            (
                "artifact_update",
                json!({"path": "artifacts/notes/a.md", "content": "y"}),
            ),
            ("artifact_delete", json!({"path": "artifacts/notes/a.md"})),
        ] {
            let said = call(tool, given, setting.clone(), &Stop::default()).unwrap();
            assert_eq!(
                said["failed"]["text"], "Workspace root cannot be a symlink.",
                "{tool}"
            );
        }
    }
    assert_eq!(
        fs::read_to_string(place.at("away/artifacts/notes/a.md")).unwrap(),
        "x"
    );
    assert!(!Path::new(&place.at("away/artifacts/code")).exists());
}
