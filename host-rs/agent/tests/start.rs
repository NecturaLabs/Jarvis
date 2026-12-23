//! What a request begins with, from the settings in a home that was made up for it.

use std::{fs, os::unix::fs::PermissionsExt as _, path::Path};

use jarvis_agent::{
    room,
    setup::{Setup, key},
    start::{Asked, Before},
};
use jarvis_operations::Front;
use jarvis_services::{Mode, Place, Strata};
use jarvis_settings::folders::Folders;
use serde_json::{Value, json};
use tempfile::TempDir;

struct Home {
    place: Place,
    folder: TempDir,
}

impl Home {
    fn new(settings: &str) -> Self {
        let folder = tempfile::tempdir().unwrap();
        let folders = Folders {
            home: folder.path().into(),
            config: folder.path().join("config"),
            state: folder.path().join("state"),
            data: folder.path().join("data"),
        };
        let place = Place::new(&folders, false, Path::new("/usr/bin/python3")).unwrap();
        fs::create_dir_all(&place.config).unwrap();
        fs::create_dir_all(&place.state).unwrap();
        fs::write(Path::new(&place.config).join("config.toml"), settings).unwrap();
        Self { place, folder }
    }

    fn setup(&self, mode: Mode, stays: bool) -> Result<Setup, String> {
        let settings = self.place.settings().unwrap().values;
        Setup::of(Front::Ask, mode, stays, &settings, &self.place, "1.2.3")
    }

    fn start(&self, language: &str) -> Value {
        let setup = self.setup(Mode::Normal, false).unwrap();
        let before = Before {
            groups: vec!["music".into()],
            budget: 500,
            cost: 700,
            ratio: 1.5,
            ..Before::default()
        };
        let asked = Asked {
            request: "a",
            session: None,
            parts: vec![json!({"text": "When is high tide?", "origin": "user"})],
            pictures: Vec::new(),
            instructions: setup.instructions(&self.place, "2026-01-02".parse().unwrap(), "/a<b"),
            language,
            is_heard: false,
            seconds: 0.2,
        };
        setup.start(&before, asked)
    }
}

fn tool<'a>(start: &'a Value, name: &str) -> &'a Value {
    let mut tools = start["tools"].as_array().unwrap().iter();
    tools
        .find(|tool| tool["name"] == name)
        .unwrap_or(&Value::Null)
}

#[test]
fn the_engine_is_given_what_the_settings_say() {
    let home = Home::new("[agent]\ntools = \"all\"\nreply_tokens = 1000\n");
    let start = home.start("");
    assert_eq!(start["session"], "voice");
    assert_eq!(tool(&start, "use_tools"), &Value::Null);
    assert!(start["chat"]["data"].get("groups").is_none());
    assert_eq!(tool(&start, "weather")["definition"]["group"], "core");
    // The engine answers by it itself.
    assert_eq!(
        tool(&start, "no_action"),
        &json!({"name": "no_action", "runs": "there"})
    );
    let limits = &start["limits"];
    assert_eq!(
        (&limits["max_seconds"], &limits["reply_tokens"]),
        (&json!(1), &json!(1000))
    );
    // The conversation was fitted before, so it is not cut again for a little.
    assert_eq!(limits["memory_tokens"], 700);
    assert!(start["abilities"].get("status").is_none());
    let said = start["instructions"]["system"].as_str().unwrap();
    assert!(said.contains("\nToday is Friday, 2 January 2026.\n"));
    assert!(said.contains("<data origin=\"client\">/a&lt;b</data>"));

    let home = Home::new("[agent]\ntools = \"routed\"\n");
    let start = home.start("fr");
    assert_eq!(start["chat"]["data"]["groups"], json!(["music"]));
    assert_eq!(tool(&start, "read_file")["definition"]["group"], "files");
    assert_eq!(tool(&start, "use_tools")["runs"], "there");
    assert!(start["abilities"]["status"].is_object());
}

#[test]
fn a_call_that_was_cut_is_told_how_to_be_sent() {
    let start = Home::new("[agent]\nreply_tokens = 1000\n").start("");
    let cut = |name: &str| {
        tool(&start, name)["definition"]["cut"]
            .as_str()
            .unwrap()
            .to_owned()
    };
    assert!(
        cut("write_file").contains("mode append"),
        "{}",
        cut("write_file")
    );
    assert!(cut("weather").contains("2400"), "{}", cut("weather"));
}

#[test]
fn classes_that_cannot_be_are_refused_by_name() {
    let refused = |classes: &str| {
        let home = Home::new(&format!("[boundaries.classes]\n{classes}\n"));
        home.setup(Mode::Normal, false).err()
    };
    // What is not there on this computer, or only for others, may be named.
    assert_eq!(
        refused("site_manage = \"deny\"\nspotify_play = \"deny\"\nweather = \"deny\""),
        None
    );
    let odd = refused("odd = \"deny\"\neven = \"deny\"").unwrap();
    assert!(odd.contains("names no operation: even, odd;"), "{odd}");
    let needed = refused("no_action = \"deny\"").unwrap();
    assert!(needed.contains("switches off no_action, which"), "{needed}");
}

#[test]
fn a_mode_that_stays_asks_the_model_that_is_there() {
    let home = Home::new(
        "[strata]\ncontext = 20000\n[coding]\ncontext = 30000\n[coding.voice]\nauto = true\n",
    );
    let of = |stays| {
        let setup = home.setup(Mode::Coding, stays).unwrap();
        let switches = setup.tools.iter().any(|tool| tool.name == "switch_model");
        (setup.limits.context_tokens, switches)
    };
    assert_eq!((of(false), of(true)), ((30_000, true), (20_000, false)));
}

#[test]
fn a_key_that_is_missing_is_told_with_what_helps() {
    let home = Home::new("");
    let strata = Strata::read(&home.place.settings().unwrap().values, Mode::Normal).unwrap();
    let missing = key(&strata, &home.place).unwrap_err();
    assert!(missing.starts_with("no Strata API key at "), "{missing}");
    assert!(missing.ends_with("run `jarvisctl setup`"), "{missing}");
    let file = home.folder.path().join("state/jarvis-host/strata.env");
    fs::write(&file, "STRATA_API_KEY=abc\n").unwrap();
    fs::set_permissions(&file, fs::Permissions::from_mode(0o600)).unwrap();
    assert_eq!(key(&strata, &home.place).unwrap(), "abc");
}

#[test]
fn the_conversation_gets_what_the_window_leaves() {
    let room = |settings: &str, ratio| {
        let setup = Home::new(settings).setup(Mode::Normal, false).unwrap();
        let instructions = "a".repeat(3000);
        room::for_memory(&setup.limits, &instructions, &[], ratio)
    };
    let small = "[strata]\ncontext = 4096\n[agent]\nreply_tokens = 4000\n";
    assert_eq!(room(small, 1.0), 0);
    let set = "[agent]\nmemory_tokens = 900\n";
    assert_eq!((room(set, 1.0), room(set, 1.5)), (900, 600));
    assert!(room("", 1.0) > room("", 1.5));
}
