//! Who may use the tools, and what a call does that nobody waits for. `tests/test_memory_program.py`
//! and `tests/test_longterm_ops.py` hold the answers to Python's.
use super::*;

const FACTS: [&str; 6] = [
    "owner_asked",
    "heard",
    "scheduled",
    "outside",
    "overlap",
    "told_empty",
];

/// The user's own request, with nothing from outside in it.
fn own() -> Value {
    json!({
        "owner_asked": true, "heard": false, "scheduled": false, "outside": false,
        "overlap": false, "told_empty": false,
    })
}

fn place() -> (tempfile::TempDir, Value) {
    let folder = tempfile::tempdir().unwrap();
    let setting = json!({"file": folder.path().join("state/memory.sqlite")});
    (folder, setting)
}

fn asked(name: &str, args: Value, request: Value, whose: Value, setting: &Value) -> Value {
    let args = json!({"args": args, "request": request, "whose": whose});
    call(name, args, setting.clone(), &Stop::default()).unwrap()
}

fn save(setting: &Value, text: &str) -> Value {
    asked(
        "memory_save",
        json!({"text": text}),
        own(),
        json!("owner"),
        setting,
    )
}

fn count(setting: &Value) -> i64 {
    let file = PathBuf::from(setting["file"].as_str().unwrap());
    Store::new(&file).count().unwrap()
}

/// Every call that needs the user's own request, on a file with one memory.
fn calls() -> [(&'static str, Value); 3] {
    [
        ("memory_save", json!({"text": "Ann lives in Porto."})),
        ("memory_search", json!({"query": "bike"})),
        ("memory_forget", json!({"id": 1})),
    ]
}

#[test]
fn a_call_that_does_not_say_all_of_its_request_is_refused() {
    let (_folder, setting) = place();
    save(&setting, "The bike is red.");
    let mut refused = 0;
    for fact in FACTS {
        for unknown in [None, Some(Value::Null), Some(json!("no")), Some(json!(0))] {
            for (name, args) in calls() {
                let mut request = own();
                match unknown.clone() {
                    None => drop(request.as_object_mut().unwrap().remove(fact)),
                    Some(value) => request[fact] = value,
                }
                let said = asked(name, args, request, json!("owner"), &setting);
                assert_eq!(
                    said["failed"]["kind"], "refused",
                    "{fact} {unknown:?}: {said}"
                );
                refused += 1;
            }
        }
    }
    assert_eq!(refused, 6 * 4 * 3);
    assert_eq!(count(&setting), 1);
}

#[test]
fn only_the_users_own_request_is_done() {
    let (_folder, setting) = place();
    save(&setting, "The bike is red.");
    for mix in 0..8 {
        let [owner_asked, heard, scheduled] = [1, 2, 4].map(|bit| mix & bit != 0);
        for (name, args) in calls() {
            let mut request = own();
            request["owner_asked"] = owner_asked.into();
            request["heard"] = heard.into();
            request["scheduled"] = scheduled.into();
            let said = asked(name, args, request, json!("owner"), &setting);
            let is_done = owner_asked && !scheduled;
            assert_eq!(said["done"]["ok"] == true, is_done, "{mix} {name}: {said}");
            assert_eq!(
                said["failed"]["kind"] == "refused",
                !is_done,
                "{mix} {name}: {said}"
            );
        }
        std::fs::remove_file(setting["file"].as_str().unwrap()).unwrap();
        save(&setting, "The bike is red.");
    }
}

#[test]
fn a_call_that_does_not_say_whose_the_memories_are_is_refused() {
    let (_folder, setting) = place();
    save(&setting, "The bike is red.");
    let recall = (
        RECALL,
        json!({"words": "what colour is the bike", "outside": true}),
    );
    for whose in [Value::Null, json!("Owner"), json!("web"), json!(true)] {
        for (name, args) in calls().into_iter().chain([recall.clone()]) {
            let said = asked(name, args, own(), whose.clone(), &setting);
            assert_eq!(said["failed"]["kind"], "refused", "{whose}: {said}");
        }
    }
    assert_eq!(count(&setting), 1);
}

/// The path alone says nothing: here it comes as an account's, by its name, by a link to its folder
/// or to the file, and by a second name of the file, also one that no file of the owner has.
#[test]
fn an_account_never_gets_the_file_of_the_owner() {
    let folder = tempfile::tempdir().unwrap();
    let state = folder.path().join("state");
    let folders = jarvis_settings::folders::Folders {
        home: folder.path().into(),
        config: folder.path().join("config"),
        state: state.clone(),
        data: folder.path().join("data"),
    };
    let profile = folder.path().join("profile/state/jarvis");
    std::fs::create_dir_all(&profile).unwrap();
    let theirs = profile.join("memory.sqlite");
    for own in [
        state.join("jarvis-host"),
        state.join("jarvis-host/sandbox"),
        folders.config.join("jarvis-host"),
        folders.config.join("jarvis-host/sandbox"),
    ] {
        let file = own.join("memory.sqlite");
        assert!(!Whose::Account.may_have(&file, &folders), "not there yet");
        std::fs::create_dir_all(&own).unwrap();
        std::fs::write(&file, "").unwrap();
        assert!(!Whose::Account.may_have(&file, &folders));
        let link = profile.join("folder");
        std::os::unix::fs::symlink(&own, &link).unwrap();
        assert!(!Whose::Account.may_have(&link.join("memory.sqlite"), &folders));
        std::fs::remove_file(&link).unwrap();
        for theirs in [&theirs, &profile.join("other.sqlite")] {
            for second in [0, 1] {
                if second == 0 {
                    std::os::unix::fs::symlink(&file, theirs).unwrap();
                } else {
                    std::fs::hard_link(&file, theirs).unwrap();
                }
                assert!(!Whose::Account.may_have(theirs, &folders), "{second}");
                std::fs::remove_file(theirs).unwrap();
            }
        }
        assert!(Whose::Owner.may_have(&file, &folders));
    }
    assert!(Whose::Account.may_have(&theirs, &folders));
}

/// The other way round: also when a fault in Python names it, and through a link.
#[test]
fn the_owner_never_gets_the_file_of_an_account() {
    let folder = tempfile::tempdir().unwrap();
    let account = folder.path().join("profiles/one");
    for (kind, name, args) in [
        (
            "state",
            "persona.json",
            (persona::NAME, json!({"style": "a pirate"})),
        ),
        (
            "config",
            "config.toml",
            (details::NAME, json!({"name": "Alex"})),
        ),
        (
            "state",
            "notes.json",
            (notes::NAME, json!({"note": "Never sing."})),
        ),
    ] {
        let theirs = account.join(kind).join("jarvis");
        std::fs::create_dir_all(&theirs).unwrap();
        let link = folder.path().join("link");
        std::os::unix::fs::symlink(&theirs, &link).unwrap();
        for within in [&theirs, &link] {
            let setting = json!({"file": within.join(name)});
            let ask = |whose: &str| asked(args.0, args.1.clone(), own(), json!(whose), &setting);
            let said = ask("owner");
            assert_eq!(said["failed"]["text"], refused("not_theirs"), "{name}");
            assert_eq!(text_of(&setting), None, "{name}");
            assert_eq!(ask("account")["done"]["ok"], true, "{name}");
            std::fs::remove_file(theirs.join(name)).unwrap();
        }
        std::fs::remove_file(&link).unwrap();
    }
}

#[test]
fn a_call_that_nobody_waits_for_changes_nothing_and_says_so() {
    let (_folder, setting) = place();
    save(&setting, "The bike is red.");
    let stop = Stop::default();
    stop.set();
    for (name, args) in calls() {
        let args = json!({"args": args, "request": own(), "whose": "owner"});
        let said = call(name, args, setting.clone(), &stop).unwrap();
        assert_eq!(said["failed"]["kind"], "stopped", "{name}: {said}");
    }
    assert_eq!(count(&setting), 1);
}

/// Its answer comes too late for the request, so it says nothing and notes no use.
#[test]
fn a_recall_ends_when_the_request_goes_on_without_it() {
    let (_folder, setting) = place();
    save(&setting, "The bike is red.");
    let recall = |until: Option<Until>| {
        let args = json!({"words": "Which bike is red?", "outside": true, "until": until});
        asked(RECALL, args, Value::Null, json!("owner"), &setting)
    };
    for late in [None, Some(Until::after(Duration::ZERO))] {
        assert_eq!(recall(late)["failed"]["kind"], "stopped");
    }
    let file = PathBuf::from(setting["file"].as_str().unwrap());
    let days = || Store::new(&file).get(1).unwrap().unwrap().recalled.len();
    assert_eq!(days(), 0);
    let found = recall(Some(Until::after(Duration::from_secs(60))));
    assert_eq!(found["done"]["ids"], json!([1]));
    assert_eq!(days(), 1);
}

/// The request then says that it goes on without it, and not that the memories cannot be read.
#[test]
fn a_recall_of_a_busy_file_ends_with_its_time() {
    let (_folder, setting) = place();
    save(&setting, "The bike is red.");
    let file = setting["file"].as_str().unwrap();
    let busy = rusqlite::Connection::open(file).unwrap();
    busy.execute_batch("BEGIN EXCLUSIVE").unwrap();
    for part in 0..30 {
        // SQLite waits for whole milliseconds, so what is over them matters.
        let until = Until::after(Duration::from_micros(20_000 + part * 33));
        let args = json!({"words": "What colour is the bike?", "outside": false, "until": until});
        let said = asked(RECALL, args, Value::Null, json!("owner"), &setting);
        assert_eq!(said["failed"]["kind"], "stopped", "{said}");
    }
}

#[test]
fn a_call_that_cannot_be_read_is_not_answered() {
    let (_folder, setting) = place();
    let stop = Stop::default();
    assert_eq!(call("memory_save", json!([]), setting, &stop), None);
    let args = json!({"args": {"text": "x"}, "request": own(), "whose": "owner"});
    assert_eq!(call("memory_save", args, json!({}), &stop), None);
}

/// A file with one note, and what changes it.
fn notes() -> (tempfile::TempDir, Value, [Value; 3]) {
    let folder = tempfile::tempdir().unwrap();
    let file = folder.path().join("notes.json");
    let state = jarvis_system::state::State {
        path: &file,
        version: 1,
    };
    state
        .write_text(br#"{"notes": [{"text": "Never sing.", "at": 1}], "version": 1}"#)
        .unwrap();
    let changes = [
        json!({"note": "Hum."}),
        json!({"remove": 1}),
        json!({"note": "Hum.", "remove": 1}),
    ];
    (folder, json!({"file": file}), changes)
}

fn text_of(setting: &Value) -> Option<String> {
    std::fs::read_to_string(setting["file"].as_str().unwrap()).ok()
}

/// `tests/test_notes.py` holds Python to the same cases.
#[test]
fn the_shared_cases_of_the_notes() {
    let cases = include_str!("../../../contracts/cases/notes.json");
    let cases: Vec<Value> = serde_json::from_str(cases).unwrap();
    assert!(cases.len() >= 30);
    for case in cases {
        let (_folder, setting, _) = notes();
        let file = setting["file"].as_str().unwrap();
        match case["before"].as_str() {
            Some(before) => std::fs::write(file, before).unwrap(),
            None => std::fs::remove_file(file).unwrap(),
        }
        let mut request = own();
        for (name, fact) in case["request"].as_object().into_iter().flatten() {
            let name = if name == "foreign" { "heard" } else { name };
            request[name] = fact.clone();
        }
        let ask = |step: &str, args: &Value| {
            let args = json!({"step": step, "args": args, "request": request, "whose": "owner"});
            call(notes::NAME, args, setting.clone(), &Stop::default()).unwrap()
        };
        let held = &ask("prepare", &case["args"])["done"];
        assert_eq!(held["drops"], case["drops"], "{}", case["about"]);
        let said = ask("run", held);
        if case["said"] == "refused" {
            let text = &*facts::notes().refused;
            let refused = json!({"failed": {"kind": "refused", "text": text}});
            assert_eq!(said, refused, "{}", case["about"]);
        } else {
            let done = &said["done"];
            let said = json!({"text": done["text"], "ok": done["ok"]});
            assert_eq!(said, case["said"], "{}", case["about"]);
            assert_eq!(done["outside"], false);
        }
        let mut after = text_of(&setting);
        if after.as_deref() != case["before"].as_str() {
            after = after.map(|text| {
                let mut parts = text.split("\"at\": ");
                let first = parts.next().unwrap().to_owned();
                parts.fold(first, |text, part| {
                    let rest = part.trim_start_matches(|letter: char| letter.is_ascii_digit());
                    assert_eq!(part.len() - rest.len(), 10, "seconds: {part}");
                    text + "\"at\": 0" + rest
                })
            });
        }
        assert_eq!(
            after.as_deref(),
            case["after"].as_str(),
            "{}",
            case["about"]
        );
    }
}

/// Another program may put a good file in its place at that moment, so only a change moves it, under the
/// lock.
#[test]
fn a_look_leaves_a_file_that_cannot_be_used_where_it_is() {
    for bad in ["{cut short", r#"{"notes": [], "version": 2}"#] {
        let (folder, setting, changes) = notes();
        std::fs::write(setting["file"].as_str().unwrap(), bad).unwrap();
        let ask = |step: &str, args: &Value| {
            let args = json!({"step": step, "args": args, "request": own(), "whose": "owner"});
            call(notes::NAME, args, setting.clone(), &Stop::default()).unwrap()
        };
        let held = &ask("prepare", &changes[0])["done"];
        assert_eq!(text_of(&setting).as_deref(), Some(bad));
        assert_eq!(ask("run", held)["done"]["ok"], true);
        let files = std::fs::read_dir(folder.path()).unwrap();
        let files = files.map(|file| file.unwrap().path());
        let is_aside = |file: &PathBuf| file.to_string_lossy().contains(".bad-");
        let aside: Vec<_> = files.filter(is_aside).collect();
        assert_eq!(aside.len(), 1);
        assert_eq!(std::fs::read_to_string(&aside[0]).unwrap(), bad);
    }
}

#[test]
fn only_the_users_own_request_changes_a_note() {
    let (_folder, setting, changes) = notes();
    let before = text_of(&setting);
    for fact in FACTS {
        for unknown in [None, Some(Value::Null), Some(json!("no")), Some(json!(0))] {
            for args in &changes {
                let mut request = own();
                match unknown.clone() {
                    None => drop(request.as_object_mut().unwrap().remove(fact)),
                    Some(value) => request[fact] = value,
                }
                let said = asked(notes::NAME, args.clone(), request, json!("owner"), &setting);
                assert_eq!(said["failed"]["kind"], "refused", "{fact} {unknown:?}");
            }
        }
    }
    for mix in 0..64 {
        let facts: Vec<_> = (0..FACTS.len()).map(|bit| mix >> bit & 1 != 0).collect();
        let request: Map<_, _> = FACTS
            .iter()
            .zip(&facts)
            .map(|(name, is)| ((*name).to_owned(), (*is).into()))
            .collect();
        if facts[0] && !facts[2] {
            continue; // the shared cases have it
        }
        for args in &changes {
            let request = request.clone().into();
            let said = asked(notes::NAME, args.clone(), request, json!("owner"), &setting);
            assert_eq!(said["failed"]["kind"], "refused", "{facts:?}");
        }
    }
    assert_eq!(text_of(&setting), before);
}

#[test]
fn a_change_of_the_notes_that_nobody_waits_for_is_not_made() {
    let (_folder, setting, changes) = notes();
    let before = text_of(&setting);
    let stop = Stop::default();
    stop.set();
    for args in changes {
        let args = json!({"args": args, "request": own(), "whose": "owner"});
        let said = call(notes::NAME, args, setting.clone(), &stop).unwrap();
        assert_eq!(said["failed"]["kind"], "stopped", "{said}");
    }
    assert_eq!(text_of(&setting), before);
}

/// Another change came between what was asked and the change.
#[test]
fn a_change_held_to_other_notes_is_not_made() {
    let (_folder, setting, _) = notes();
    let before = text_of(&setting);
    for drops in [
        json!([]),
        json!(["Hum."]),
        json!(["Never sing.", "Hum."]),
        json!("x"),
    ] {
        let args = json!({"remove": 1, "drops": drops});
        let said = asked(notes::NAME, args, own(), json!("owner"), &setting);
        assert_eq!(said["done"]["text"], facts::notes().say("changed", &[]));
        assert_eq!(said["done"]["ok"], false);
    }
    assert_eq!(text_of(&setting), before);
}

/// What the cases of the style and the details say of a request, on top of the user's own.
fn request_of(case: &Value) -> Value {
    let mut request = own();
    for (name, fact) in case["request"].as_object().into_iter().flatten() {
        let name = if name == "foreign" { "heard" } else { name };
        request[name] = fact.clone();
    }
    request
}

/// An answer as the cases write it.
fn as_case(said: &Value) -> Value {
    let failed = &said["failed"];
    match failed["kind"].as_str() {
        Some(kind) => json!({kind: failed["text"]}),
        None => json!({"text": said["done"]["text"], "ok": said["done"]["ok"]}),
    }
}

fn cases(of: &str) -> Vec<Value> {
    let cases = include_str!("../../../contracts/cases/persona.json");
    let mut cases: Value = serde_json::from_str(cases).unwrap();
    serde_json::from_value(cases[of].take()).unwrap()
}

/// A folder for one file with this text in it, or without the file.
fn file(name: &str, text: Option<&str>) -> (tempfile::TempDir, Value) {
    let folder = tempfile::tempdir().unwrap();
    let file = folder.path().join(name);
    if let Some(text) = text {
        std::fs::write(&file, text).unwrap();
        let private = std::os::unix::fs::PermissionsExt::from_mode(0o600);
        std::fs::set_permissions(&file, private).unwrap();
    }
    (folder, json!({"file": file}))
}

/// `tests/test_persona.py` holds Python to the same cases.
#[test]
fn the_shared_cases_of_the_style() {
    let cases = cases(persona::NAME);
    assert!(cases.len() >= 40);
    for case in cases {
        let (_folder, setting) = file("persona.json", case["before"].as_str());
        let (args, words) = (&case["args"], &case["words"]);
        let args =
            json!({"args": args, "request": request_of(&case), "whose": "owner", "words": words});
        let said = call(persona::NAME, args, setting.clone(), &Stop::default()).unwrap();
        assert_eq!(as_case(&said), case["said"], "{}", case["about"]);
        let after = text_of(&setting);
        assert_eq!(
            after.as_deref(),
            case["after"].as_str(),
            "{}",
            case["about"]
        );
    }
}

/// `tests/test_owner.py` holds Python to the same cases, and reads the rest of the file as well.
#[test]
fn the_shared_cases_of_the_details() {
    let folders = jarvis_settings::folders::Folders::of_user().unwrap();
    let newest = jarvis_settings::newest();
    let cases = cases(details::NAME);
    assert!(cases.len() >= 25);
    for case in cases {
        let before = case["before"].as_str().map(|text| {
            text.replace("{version}", &newest.to_string())
                .replace("{newer}", &(newest + 1).to_string())
        });
        let (_folder, setting) = file("config.toml", before.as_deref());
        let whose = case.get("whose").cloned().unwrap_or_else(|| json!("owner"));
        let args = case["args"].clone();
        let said = asked(details::NAME, args, request_of(&case), whose, &setting);
        assert_eq!(as_case(&said), case["said"], "{}", case["about"]);
        let after = text_of(&setting);
        if case["after"].is_null() {
            assert_eq!(after, before, "{}", case["about"]);
            continue;
        }
        let after = after.unwrap();
        for comment in case["after"]["comments"].as_array().unwrap() {
            assert!(
                after.contains(comment.as_str().unwrap()),
                "{}",
                case["about"]
            );
        }
        let settings = jarvis_settings::parse(&after, &folders).unwrap().values;
        for (name, now) in settings["owner"].as_object().unwrap() {
            let says = case["after"]["says"]["owner"].get(name);
            assert_eq!(*now, says.cloned().unwrap_or_else(|| json!("")), "{name}");
        }
    }
}

/// The style and the details, each in a file that is there, with a change of it.
fn kept() -> [(&'static str, Value, tempfile::TempDir, Value); 2] {
    let style = r#"{"style": "Short.", "language": "fr", "version": 1}"#;
    let (one, style) = file("persona.json", Some(style));
    let (other, settings) = file("config.toml", Some("[owner]\nname = \"Sam\"\n"));
    [
        (persona::NAME, json!({"style": "a pirate"}), one, style),
        (details::NAME, json!({"name": "Alex"}), other, settings),
    ]
}

#[test]
fn only_the_users_own_request_changes_the_style_and_the_details() {
    for (name, args, _folder, setting) in kept() {
        let before = text_of(&setting);
        for fact in FACTS {
            for unknown in [None, Some(Value::Null), Some(json!("no")), Some(json!(0))] {
                let mut request = own();
                match unknown.clone() {
                    None => drop(request.as_object_mut().unwrap().remove(fact)),
                    Some(value) => request[fact] = value,
                }
                let said = asked(name, args.clone(), request, json!("owner"), &setting);
                assert_eq!(
                    said["failed"]["kind"], "refused",
                    "{name} {fact} {unknown:?}"
                );
            }
        }
        for whose in [Value::Null, json!("Owner"), json!("web")] {
            let said = asked(name, args.clone(), own(), whose, &setting);
            assert_eq!(said["failed"]["kind"], "refused", "{name}");
        }
        for mix in 0..64 {
            let facts: Vec<_> = (0..FACTS.len()).map(|bit| mix >> bit & 1 != 0).collect();
            let names = FACTS.iter().zip(&facts);
            let request: Map<_, _> = names
                .map(|(name, is)| ((*name).to_owned(), (*is).into()))
                .collect();
            let is_own = facts[0] && !facts[2] && !(name == persona::NAME && facts[4]);
            if is_own {
                continue; // the shared cases have it
            }
            let said = asked(name, args.clone(), request.into(), json!("owner"), &setting);
            assert_eq!(said["failed"]["kind"], "refused", "{name} {facts:?}");
        }
        assert_eq!(text_of(&setting), before, "{name}");
    }
}

#[test]
fn a_change_of_the_style_or_the_details_that_nobody_waits_for_is_not_made() {
    for (name, args, _folder, setting) in kept() {
        let before = text_of(&setting);
        let stop = Stop::default();
        stop.set();
        let args = json!({"args": args, "request": own(), "whose": "owner"});
        let said = call(name, args, setting.clone(), &stop).unwrap();
        assert_eq!(said["failed"]["kind"], "stopped", "{name}: {said}");
        assert_eq!(text_of(&setting), before, "{name}");
    }
}

/// The settings file has one name, and no other file is taken for it.
#[test]
fn the_details_go_into_no_other_file() {
    let (folder, setting) = file("other.toml", Some("[owner]\n"));
    let args = json!({"name": "Alex"});
    let said = asked(details::NAME, args, own(), json!("owner"), &setting);
    assert_eq!(said["failed"]["kind"], "failed");
    assert_eq!(text_of(&setting).as_deref(), Some("[owner]\n"));
    assert_eq!(std::fs::read_dir(folder.path()).unwrap().count(), 1);
}
