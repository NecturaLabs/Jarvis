//! Who may use the tools, and what a call does that nobody waits for. `tests/test_memory_program.py`
//! and `tests/test_longterm_ops.py` hold the answers to Python's.
use super::*;

const FACTS: [&str; 5] = ["owner_asked", "heard", "scheduled", "outside", "told_empty"];

/// The user's own request, with nothing from outside in it.
fn own() -> Value {
    json!({
        "owner_asked": true, "heard": false, "scheduled": false, "outside": false,
        "told_empty": false,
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
    assert_eq!(refused, 5 * 4 * 3);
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
    for own in [state.join("jarvis-host"), state.join("jarvis-host/sandbox")] {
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

#[test]
fn a_call_that_cannot_be_read_is_not_answered() {
    let (_folder, setting) = place();
    let stop = Stop::default();
    assert_eq!(call("memory_save", json!([]), setting, &stop), None);
    let args = json!({"args": {"text": "x"}, "request": own(), "whose": "owner"});
    assert_eq!(call("memory_save", args, json!({}), &stop), None);
}
