//! The cases of `contracts/cases/memory.json`, which `tests/test_memory_cases.py` runs too, and what
//! only this store does.
use super::*;
use std::{fs, path::PathBuf};

/// The tables as the Python store and the terminal client made them before this crate.
const OLD: &str = include_str!("../../tests/memory_schema.sql");

fn cases() -> Value {
    serde_json::from_str(include_str!("../../../contracts/cases/memory.json")).unwrap()
}

fn list<'a>(value: &'a Value, name: &str) -> &'a Vec<Value> {
    value[name].as_array().unwrap()
}

fn words(value: &Value) -> Vec<String> {
    let words = value.as_array().into_iter().flatten();
    words
        .map(|word| word.as_str().unwrap().to_owned())
        .collect()
}

/// A private folder, and the path of a store in it that is not there yet.
fn place() -> (tempfile::TempDir, PathBuf) {
    let folder = tempfile::tempdir().unwrap();
    let path = folder.path().join("state/memory.sqlite");
    (folder, path)
}

fn at(path: &Path, now: f64) -> Store<'_> {
    Store {
        now: Some(now),
        ..Store::new(path)
    }
}

fn add(store: Store<'_>, text: &str) -> Memory {
    match store
        .save(New {
            text,
            separate: true,
            ..New::default()
        })
        .unwrap()
    {
        Saved::New(memory) => memory,
        other => panic!("{other:?}"),
    }
}

/// A file as an earlier version left it, with one memory.
fn old(path: &Path) {
    file::open(path, Use::Add, WAIT, |_| Ok(())).unwrap();
    fs::write(path, "").unwrap();
    let db = Connection::open(path).unwrap();
    db.execute_batch(OLD).unwrap();
    db.execute("INSERT INTO memories(text, same, saved, changed) VALUES ('The bike is red.', 'the bike is red', 5, 5)", [])
        .unwrap();
}

#[test]
fn texts_and_topics_are_kept_or_refused_as_the_shared_cases_say() {
    let cases = cases();
    for case in list(&cases, "lines") {
        let kept = rules::line(case["text"].as_str().unwrap());
        let said = match &kept {
            Ok(line) => ("kept", line),
            Err(why) => ("refused", why),
        };
        assert_eq!(case[said.0], *said.1, "{case}");
    }
    for case in list(&cases, "long_lines") {
        let count = case["count"].as_u64().unwrap() as usize;
        let kept = rules::line(&case["character"].as_str().unwrap().repeat(count));
        assert_eq!(case["kept"], kept.is_ok(), "{case}");
        if let Err(why) = kept {
            assert_eq!(why, "a memory takes at most 300 characters");
        }
    }
    for case in list(&cases, "topics") {
        match rules::topics(words(&case["given"]).iter().map(String::as_str)) {
            Ok(kept) => assert_eq!(case["kept"], json!(kept), "{case}"),
            Err(why) => assert_eq!(case["refused"], why, "{case}"),
        }
    }
}

#[test]
fn equal_texts_and_secrets_are_told_as_the_shared_cases_say() {
    let cases = cases();
    for case in list(&cases, "same") {
        let form = rules::same(case["text"].as_str().unwrap());
        assert_eq!(case["form"], form, "{case}");
    }
    for case in list(&cases, "secrets") {
        let why = rules::secret(case["text"].as_str().unwrap()).unwrap_or_default();
        assert_eq!(case["why"], why, "{case}");
    }
}

#[test]
fn a_search_finds_what_the_shared_cases_say() {
    let cases = cases();
    let (_folder, path) = place();
    for memory in list(&cases, "store") {
        let new = New {
            text: memory["text"].as_str().unwrap(),
            topics: Some(&words(&memory["topics"])),
            separate: true,
            ..New::default()
        };
        assert!(matches!(at(&path, 0.0).save(new).unwrap(), Saved::New(_)));
    }
    for case in list(&cases, "searches") {
        let query = case["query"].as_str().unwrap();
        let found = Store::new(&path).search(query, rules::KEPT, 0).unwrap();
        let ids: Vec<_> = found.iter().map(|memory| memory.id).collect();
        assert_eq!(case["found"], json!(ids), "{query}");
    }
}

#[test]
fn programs_read_a_memory_as_the_shared_cases_say() {
    for case in list(&cases(), "entries") {
        let row = &case["row"];
        let text = |name: &str| row[name].as_str().unwrap().to_owned();
        let memory = Memory {
            id: row["id"].as_i64().unwrap(),
            text: text("text"),
            topics: text("topics").lines().map(str::to_owned).collect(),
            saved: row["saved"].as_f64().unwrap(),
            changed: row["changed"].as_f64().unwrap(),
            outside: row["outside"].as_bool().unwrap(),
            recalled: text("recalled")
                .split_whitespace()
                .map(str::to_owned)
                .collect(),
            revision: row["revision"].as_i64().unwrap(),
        };
        assert_eq!(memory.entry(), case["entry"]);
        assert_eq!(memory.stamp(), case["stamp"], "{case}");
    }
}

#[test]
fn a_file_of_an_earlier_version_is_copied_before_its_first_change() {
    let (_folder, path) = place();
    old(&path);
    let before = fs::read(&path).unwrap();
    assert_eq!(Store::new(&path).search("bikes", 8, 0).unwrap().len(), 1);
    assert_eq!(before, fs::read(&path).unwrap(), "a read changes nothing");
    assert!(!backup(&path).exists());

    add(at(&path, 9.0), "Ann lives in Porto.");
    let copy = Store::new(&backup(&path)).newest(8, 0).unwrap();
    assert_eq!(copy.len(), 1);
    assert_eq!(copy[0].text, "The bike is red.");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = backup(&path).metadata().unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
    }

    // One copy, of the file as it was. A later change makes no other.
    add(at(&path, 10.0), "The cat is called Tom.");
    assert_eq!(Store::new(&backup(&path)).count().unwrap(), 1);
    Store::new(&path).drop_backup().unwrap();
    add(at(&path, 11.0), "The dog is called Rex.");
    assert!(!backup(&path).exists());
    Store::new(&path).drop_backup().unwrap();
}

#[test]
fn what_is_forgotten_is_in_no_file() {
    let (_folder, path) = place();
    old(&path);
    let store = at(&path, 9.0);
    add(store, "Ann lives in Porto.");
    assert!(backup(&path).exists());
    assert_eq!(
        store.forget(1, Read::default()).unwrap().text,
        "The bike is red."
    );
    for entry in fs::read_dir(path.parent().unwrap()).unwrap() {
        let bytes = fs::read(entry.unwrap().path()).unwrap();
        for word in [&b"bike"[..], b"red"] {
            assert!(!bytes.windows(word.len()).any(|part| part == word));
        }
    }
}

#[test]
fn an_old_copy_goes_by_itself() {
    let (_folder, path) = place();
    old(&path);
    add(at(&path, 9.0), "Ann lives in Porto.");
    let days = |days: u64| std::time::SystemTime::now() - Duration::from_secs(days * 24 * 3600);
    let copy = fs::File::options().write(true).open(backup(&path)).unwrap();
    copy.set_modified(days(29)).unwrap();
    Store::new(&path).count().unwrap();
    assert!(backup(&path).exists());
    copy.set_modified(days(31)).unwrap();
    Store::new(&path).count().unwrap();
    assert!(!backup(&path).exists());
}

#[test]
fn a_change_is_held_to_what_was_read() {
    let (_folder, path) = place();
    let store = at(&path, 5.0);
    let first = add(store, "The bike is red.");
    let stamp = first.stamp();
    let read = Read {
        revision: Some(1),
        stamp: Some(&stamp),
    };
    let new = New {
        text: "The bike is blue.",
        replaces: Some((1, read)),
        ..New::default()
    };
    let Saved::Replaced(second) = store.save(new).unwrap() else {
        panic!("it was not replaced")
    };
    assert_eq!((second.revision, second.saved), (2, 5.0));
    assert!(matches!(store.save(new), Err(Error::Changed(1))));
    assert!(matches!(store.forget(1, read), Err(Error::Changed(1))));
    assert!(matches!(
        store.forget(7, Read::default()),
        Err(Error::Missing(7))
    ));
    assert_eq!(store.get(1).unwrap(), Some(second));
}

#[test]
fn nothing_is_made_to_read_or_forget_what_is_not_there() {
    let (folder, path) = place();
    let store = Store::new(&path);
    assert_eq!(store.count().unwrap(), 0);
    assert!(store.recall("the red bike", true).unwrap().is_empty());
    assert!(matches!(
        store.forget(1, Read::default()),
        Err(Error::Missing(1))
    ));
    assert_eq!(store.clear().unwrap(), 0);
    assert_eq!(fs::read_dir(folder.path()).unwrap().count(), 0);
}

#[test]
fn no_error_says_a_word_of_a_memory() {
    let (_folder, path) = place();
    let store = at(&path, 5.0);
    add(store, "The bike is red.");
    let secret = "The bike opens with ghp_abcdefghijklmnopqrstuvwxyz0123.";
    let long = "bike ".repeat(90);
    let mut errors = Vec::new();
    for text in [secret, &long, " "] {
        errors.push(
            store
                .save(New {
                    text,
                    ..New::default()
                })
                .unwrap_err(),
        );
    }
    errors.push(store.forget(9, Read::default()).unwrap_err());
    // A file whose rows are not what they should be.
    let db = Connection::open(&path).unwrap();
    db.execute("UPDATE memories SET saved = 'bike'", [])
        .unwrap();
    errors.push(store.newest(8, 0).unwrap_err());
    drop(db);
    fs::write(&path, "bike ".repeat(400)).unwrap();
    errors.push(store.newest(8, 0).unwrap_err());
    for error in errors {
        let said = format!("{error} {error:?}");
        assert!(!said.contains("bike") && !said.contains("ghp"), "{said}");
    }
}

#[cfg(unix)]
#[test]
fn a_file_that_is_not_the_users_own_private_one_is_refused() {
    use std::os::unix::fs::{PermissionsExt, symlink};
    let (_folder, path) = place();
    add(at(&path, 5.0), "The bike is red.");
    let refused = |why: &str| {
        let error = Store::new(&path).count().unwrap_err().to_string();
        assert!(error.contains(why), "{error}");
    };
    fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
    refused("not private");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    let folder = path.parent().unwrap();
    fs::set_permissions(folder, fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(Store::new(&path).count().unwrap(), 1);
    assert_eq!(
        folder.metadata().unwrap().permissions().mode() & 0o777,
        0o700
    );
    let real = path.with_file_name("other.sqlite");
    fs::rename(&path, &real).unwrap();
    symlink(&real, &path).unwrap();
    refused("a link");
    fs::remove_file(&path).unwrap();
    fs::create_dir(&path).unwrap();
    refused("owner's own");
}

#[test]
fn a_file_of_a_newer_jarvis_is_left_alone() {
    let (_folder, path) = place();
    add(at(&path, 5.0), "The bike is red.");
    let db = Connection::open(&path).unwrap();
    db.pragma_update(None, "user_version", 2).unwrap();
    drop(db);
    let error = Store::new(&path).count().unwrap_err();
    assert_eq!(
        error.to_string(),
        "the memory file was written by a newer Jarvis"
    );
}

#[test]
fn a_recall_does_not_wait_to_note_the_day() {
    let (_folder, path) = place();
    let store = at(&path, 100_000.0);
    add(store, "The bike of Ann is red.");
    let mut db = Connection::open(&path).unwrap();
    let busy = db
        .transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)
        .unwrap();
    let before = std::time::Instant::now();
    let found = store
        .recall("What colour is the red bike of Ann?", true)
        .unwrap();
    assert_eq!(found.len(), 1);
    assert!(before.elapsed() < Duration::from_secs(1));
    drop(busy);
    assert!(store.get(1).unwrap().unwrap().recalled.is_empty());
    store
        .recall("What colour is the red bike of Ann?", true)
        .unwrap();
    assert_eq!(store.get(1).unwrap().unwrap().recalled, ["1970-01-02"]);
}
