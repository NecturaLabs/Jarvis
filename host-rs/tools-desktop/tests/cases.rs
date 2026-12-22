//! The windows and programs that the shared cases name, as Python answers them too
//! (`contracts/cases/desktop.json`, `tests/test_desktop_cases.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    collections::BTreeMap,
    env, fs,
    io::{Read as _, Write as _},
    os::unix::net::UnixListener,
    path::{Path, PathBuf},
    sync::atomic::{AtomicU32, Ordering},
    thread,
};

use jarvis_tools_desktop::{call, entries::Programs, game};
use serde::Deserialize;
use serde_json::{Value, json};

#[derive(Deserialize)]
struct Cases {
    windows: Vec<Windows>,
    programs: Vec<Installed>,
    steam: Vec<Steam>,
}

#[derive(Deserialize)]
struct Windows {
    /// What Hyprland answers, as it sends it.
    clients: String,
    monitors: String,
    workspace: Option<String>,
    answer: Value,
}

#[derive(Deserialize)]
struct Installed {
    files: BTreeMap<String, String>,
    folders: Vec<String>,
    installed: Value,
    games: Vec<(String, Option<bool>)>,
    /// A window's class, whether Hyprland lists it as a game, and whether it is left alone.
    spared: Vec<(String, bool, bool)>,
}

#[derive(Deserialize)]
struct Steam {
    files: BTreeMap<String, String>,
    roots: Vec<String>,
    games: Value,
}

fn cases() -> Cases {
    let usual = || Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/cases/desktop.json");
    let file = env::var_os("JARVIS_DESKTOP_CASES").map_or_else(usual, PathBuf::from);
    serde_json::from_slice(&fs::read(file).unwrap()).unwrap()
}

/// A folder with the files of a case, removed at the end.
struct Root(PathBuf);

impl Root {
    fn new(files: &BTreeMap<String, String>) -> Self {
        static MADE: AtomicU32 = AtomicU32::new(0);
        let made = MADE.fetch_add(1, Ordering::Relaxed);
        let name = format!("jarvis-tools-desktop-{}-{made}", std::process::id());
        let root = fs::canonicalize(env::temp_dir()).unwrap().join(name);
        fs::create_dir(&root).unwrap();
        for (name, content) in files {
            let path = root.join(name);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, content.replace("<root>", root.to_str().unwrap())).unwrap();
        }
        Self(root)
    }

    fn places(&self, below: &[String]) -> Vec<PathBuf> {
        below.iter().map(|name| self.0.join(name)).collect()
    }
}

impl Drop for Root {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

/// Answers as Hyprland does: a list, and then the end of the connection.
fn hyprland(socket: &Path, clients: String, monitors: String) {
    let listener = UnixListener::bind(socket).unwrap();
    thread::spawn(move || {
        for stream in listener.incoming() {
            let mut stream = stream.unwrap();
            let mut asked = [0; 64];
            let size = stream.read(&mut asked).unwrap();
            let answer = match &asked[..size] {
                b"j/clients" => &clients,
                b"j/monitors" => &monitors,
                _ => "unknown request",
            };
            let _ = stream.write_all(answer.as_bytes());
        }
    });
}

#[test]
fn windows_are_listed_as_the_cases_say() {
    for case in cases().windows {
        let root = Root::new(&BTreeMap::new());
        let socket = root.0.join("socket");
        hyprland(&socket, case.clients.clone(), case.monitors);
        let args = json!({"workspace": case.workspace});
        let mut said = call("pc_windows", args, json!({"socket": socket})).unwrap();
        let said = if said["failed"].is_null() {
            let mut done = said["done"].take();
            let rows = done.as_object_mut().unwrap().remove("rows").unwrap();
            for (row, line) in rows.as_array().unwrap().iter().zip(1..) {
                let text = done["text"].as_str().unwrap().lines().nth(line);
                assert_eq!(text, row.as_str());
            }
            done
        } else {
            let failed = &said["failed"];
            assert_eq!(failed["kind"], "operation");
            json!({"failed": failed["text"], "open": failed["open"]})
        };
        assert_eq!(said, case.answer, "{}", case.clients);
    }
}

#[test]
fn programs_are_found_as_the_cases_say() {
    for case in cases().programs {
        let root = Root::new(&case.files);
        let folders = root.places(&case.folders);
        let said = call("installed_programs", json!({}), json!({"entries": folders})).unwrap();
        assert_eq!(said["done"], case.installed, "{:#?}", case.files);
        let programs = Programs::new(&folders);
        for (class, is_game) in case.games {
            assert_eq!(
                programs.is_game(&class),
                is_game,
                "{class}: {:#?}",
                case.files
            );
        }
        for (class, marked, spared) in case.spared {
            let may_be = game::may_be(&class, marked, &programs);
            assert_eq!(may_be, spared, "{class}: {:#?}", case.files);
        }
    }
}

#[test]
fn steams_games_are_found_as_the_cases_say() {
    for case in cases().steam {
        let root = Root::new(&case.files);
        let roots = root.places(&case.roots);
        let said = call("installed_programs", json!({}), json!({"steam": roots})).unwrap();
        assert_eq!(said["done"], case.games, "{:#?}", case.files);
    }
}

/// A Hyprland that cannot be asked, or hangs, is no empty desktop, and does not keep the call.
#[test]
fn windows_that_cannot_be_read_are_an_error() {
    let root = Root::new(&BTreeMap::new());
    let socket = root.0.join("socket");
    for setting in [json!({"socket": null}), json!({"socket": socket})] {
        let said = call("pc_windows", json!({}), setting).unwrap();
        assert!(said["failed"]["text"].is_string(), "{said}");
    }
    let hangs = UnixListener::bind(&socket).unwrap(); // it takes connections and never answers
    let said = call("pc_windows", json!({}), json!({"socket": socket})).unwrap();
    assert!(said["failed"]["text"].is_string(), "{said}");
    drop(hangs);
}

#[test]
fn a_pipe_in_the_place_of_an_entry_is_passed_over() {
    let root = Root::new(&BTreeMap::new());
    let pipe = root.0.join("a.desktop");
    let made = std::process::Command::new("mkfifo").arg(pipe).status();
    assert!(made.unwrap().success());
    let said = call(
        "installed_programs",
        json!({}),
        json!({"entries": [root.0]}),
    )
    .unwrap();
    assert_eq!(said, json!({"done": {}}));
}

/// A file of exactly the size that is allowed is read, and one that is a byte larger is not.
#[test]
fn files_that_are_too_large_are_passed_over() {
    let contract = include_str!("../../../contracts/desktop.json");
    let contract: Value = serde_json::from_str(contract).unwrap();
    let limit = |name: &str| usize::try_from(contract["limits"][name].as_u64().unwrap()).unwrap();
    let entry = "[Desktop Entry]\nType=Application\nName=Editor\nExec=editor\n#";
    let game = "\"AppState\"\n{\n\"appid\" \"620\"\n\"name\" \"Portal\"\n\"StateFlags\" \"4\"\n}\n";
    let filled = |text: &str, size: usize| text.to_owned() + &" ".repeat(size - text.len());
    for (more, expected) in [(0, vec!["editor", "portal"]), (1, vec![])] {
        let files = BTreeMap::from([
            (
                "a/editor.desktop".to_owned(),
                filled(entry, limit("entry_bytes") + more),
            ),
            (
                "steamapps/appmanifest_620.acf".to_owned(),
                filled(game, limit("steam_bytes") + more),
            ),
        ]);
        let root = Root::new(&files);
        let setting = json!({"entries": [root.0.join("a")], "steam": [root.0]});
        let said = call("installed_programs", json!({}), setting).unwrap();
        let found: Vec<_> = said["done"].as_object().unwrap().keys().collect();
        assert_eq!(found, expected);
    }
}
