//! What the fronts are offered under the settings as they ship.

use jarvis_operations::{
    Ask, Channel, Front, There, Voice, groups, of_music, offered, web::catalogue,
};
use jarvis_settings::folders::Folders;
use jarvis_tools_guides::shelf::Shelf;
use serde_json::{Map, Value, json};

fn settings(text: &str) -> Map<String, Value> {
    let folders = Folders {
        home: "/home/someone".into(),
        config: "/home/someone/.config".into(),
        state: "/home/someone/.local/state".into(),
        data: "/home/someone/.local/share".into(),
    };
    jarvis_settings::parse(text, &folders).unwrap().values
}

/// A computer that has everything.
fn there(guides: Shelf) -> There {
    There {
        browser: true,
        bwrap: true,
        pdf: true,
        workspace: Some("~/Jarvis".into()),
        guides,
        own_files: vec!["config".into()],
        coding_title: "Some Model".into(),
        can_switch: true,
        switch_loads: true,
        web_shell_s: 90,
        voice: Voice {
            authority: true,
            recalls_s: 10,
            records: true,
            speaks: true,
            watches: true,
        },
        ..There::default()
    }
}

const FRONTS: [Front; 4] = [Front::Voice, Front::Ask, Front::SpeechTest, Front::Web];
const EVERYTHING: &str = "[audio]\nlisten_to_pc = true\n[shell]\nenabled = true\n[coding.shell]\nenabled = true\n\
                          [chat]\ntools = \"routed\"\nbrowser = true\n[agent]\nbrowser = true\n\
                          [spotify]\nclient_id = \"0123456789abcdef0123456789abcdef\"\n";

/// Nobody fills in a place by chance: a name that lacks is an error for every front, in both modes.
#[test]
fn every_definition_can_be_filled_in() {
    let settings = settings(EVERYTHING);
    let there = there(Shelf::of_web());
    let mut seen = std::collections::BTreeSet::new();
    for coding in [false, true] {
        let chat = Ask::of_channel(Channel::Chat, coding, &settings, &there);
        let fronts = FRONTS.map(|front| Ask::of(front, coding, &settings, &there));
        for ask in fronts.into_iter().chain([chat]) {
            let tools = offered(&ask).unwrap();
            assert_eq!(tools.last().unwrap().name, "no_action");
            for tool in tools {
                let whole = tool.schema().to_string() + &tool.first_note;
                assert!(!whole.contains("$when"), "{}", tool.name);
                seen.insert(tool.name);
            }
        }
    }
    let missing: Vec<_> = jarvis_operations::names()
        .filter(|name| !seen.contains(*name))
        .collect();
    assert_eq!(missing, ["os_skill"], "only a computer with Omarchy has it");
}

#[test]
fn a_tool_that_is_switched_off_is_not_offered_and_leaves_its_group() {
    let more = "[boundaries.classes]\nweb_search = \"deny\"\nweather = \"deny\"\n";
    let (all, less) = (
        settings(EVERYTHING),
        settings(&(EVERYTHING.to_owned() + more)),
    );
    let there = there(Shelf::default());
    let names = |settings| {
        let tools = offered(&Ask::of(Front::Web, false, settings, &there)).unwrap();
        let groups = groups(&tools);
        let names: Vec<_> = tools.into_iter().map(|tool| tool.name).collect();
        (names, groups)
    };
    let ((all, _), (less, groups)) = (names(&all), names(&less));
    let gone: Vec<_> = all.iter().filter(|name| !less.contains(name)).collect();
    assert_eq!(gone, ["weather", "web_search"]);
    assert!(
        groups
            .iter()
            .all(|group| group.tools.iter().all(|tool| tool != "web_search"))
    );
    // Without a guide there is nothing to read.
    assert!(!all.contains(&"read_skill".to_owned()));
}

#[test]
fn the_view_of_a_channel_has_what_its_fronts_have() {
    let settings = settings(EVERYTHING);
    let there = there(Shelf::of_web());
    let ask = Ask::of_channel(Channel::Chat, true, &settings, &there);
    let names: Vec<_> = offered(&ask)
        .unwrap()
        .into_iter()
        .map(|tool| tool.name)
        .collect();
    for name in ["run_command", "sing", "todo_write", "show_image"] {
        assert!(names.contains(&name.to_owned()), "{name}");
    }
    assert!(!names.contains(&"site_manage".to_owned()));
}

#[test]
fn the_web_words_a_tool_for_its_user_and_names_it_as_the_engine_does() {
    let settings = settings("");
    let there = there(Shelf::of_web());
    let tools = offered(&Ask::of(Front::Web, false, &settings, &there)).unwrap();
    let said = catalogue(&tools);
    let names = said["tools"].as_array().unwrap().iter();
    let names: Vec<_> = names
        .map(|tool| tool["schema"]["function"]["name"].clone())
        .collect();
    assert!(names.contains(&json!("keep_instruction")));
    for own in ["remember", "run_command", "read_file", "no_action"] {
        assert!(!names.contains(&json!(own)), "{own}");
    }
    assert!(
        said["described"]["run_command"]
            .as_str()
            .unwrap()
            .contains("90 seconds")
    );
    let text = said.to_string();
    assert!(!text.contains("the owner"));
    let create = tools
        .iter()
        .find(|tool| tool.name == "artifact_create")
        .unwrap();
    assert!(
        create
            .check(&json!({"kind": "notes", "title": "A", "part": 65}))
            .is_err()
    );
    assert!(create.hashed.contains(&"content".to_owned()));
}

#[test]
fn a_tool_of_spotify_follows_its_settings() {
    let setting = json!({"queue_max": 7, "playlist_changes": false});
    let setting = setting.as_object().unwrap();
    let queue = of_music("spotify_queue", setting).unwrap();
    let checked = queue.check(&json!({"query": "a", "count": 50})).unwrap();
    assert_eq!(checked["count"], 7);
    let library = of_music("spotify_library", setting).unwrap();
    assert!(library.check(&json!({"change": "unlike"})).is_ok());
    assert!(of_music("weather", setting).is_none());
    assert!(of_music("spotify_nothing", setting).is_none());
}
