//! The cases of `contracts/cases/memory.json`, which `tests/test_memory_cases.py` runs too, and what
//! only this store does.
use super::*;
use rusqlite::trace::{TraceEvent, TraceEventCodes};
use std::{
    cell::{Cell, RefCell},
    fs,
    path::PathBuf,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
};

mod copies;
mod kept;

/// The tables as the Python store and the terminal client made them before this crate.
const OLD: &str = include_str!("../../tests/memory_schema.sql");

type Act = Box<dyn FnMut(&str)>;

thread_local! {
    static MEANWHILE: RefCell<Option<Act>> = const { RefCell::new(None) };
    /// The rows SQLite gave to the store, and the words it looked up in the index.
    static READ: Cell<(usize, usize)> = const { Cell::new((0, 0)) };
    /// The steps SQLite took, also for rows that it read and did not give.
    static STEPS: Cell<usize> = const { Cell::new(0) };
    static CUT: Cell<bool> = const { Cell::new(false) };
}

/// Fails the writing of a copy, when a test says so.
pub fn cut() -> std::io::Result<()> {
    if CUT.get() {
        return Err(std::io::ErrorKind::StorageFull.into());
    }
    Ok(())
}

/// Lets a test do something in the middle of a call.
pub fn reached(point: &str) {
    // Taken out meanwhile: what it does may open a store too.
    if let Some(mut act) = MEANWHILE.take() {
        act(point);
        MEANWHILE.set(Some(act));
    }
}

/// Runs `work` while `act` is done once, when the store has come to `point`.
fn meanwhile<T>(point: &'static str, act: impl FnOnce() + 'static, work: impl FnOnce() -> T) -> T {
    let mut act = Some(act);
    MEANWHILE.set(Some(Box::new(move |at| {
        if at == point
            && let Some(act) = act.take()
        {
            act();
        }
    })));
    let done = work();
    MEANWHILE.set(None);
    done
}

pub fn watch(db: &mut Connection) {
    let count = |event: TraceEvent<'_>| {
        let (rows, words) = READ.get();
        READ.set(match event {
            TraceEvent::Row(_) => (rows + 1, words),
            TraceEvent::Stmt(_, sql) if sql.contains("FROM memory_vocab") => (rows, words + 1),
            _ => (rows, words),
        });
    };
    let seen = TraceEventCodes::SQLITE_TRACE_ROW | TraceEventCodes::SQLITE_TRACE_STMT;
    db.trace_v2(seen, Some(count)).unwrap();
    let step = || {
        STEPS.set(STEPS.get() + 100);
        false
    };
    db.progress_handler(100, Some(step)).unwrap();
}

/// How many rows were read, and words looked up, for what `work` gives.
fn counted<T>(work: impl FnOnce() -> T) -> (T, usize, usize) {
    READ.set((0, 0));
    let done = work();
    let (rows, words) = READ.get();
    (done, rows, words)
}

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

fn at(path: &Path, now: f64) -> Store<'static> {
    Store {
        now: Some(now),
        ..Store::new(path)
    }
}

fn add(store: &Store<'_>, text: &str) -> Memory {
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
    at(path, 0.0).open(Use::Add, |_| Ok(())).unwrap();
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

    add(&at(&path, 9.0), "Ann lives in Porto.");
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
    add(&at(&path, 10.0), "The cat is called Tom.");
    assert_eq!(Store::new(&backup(&path)).count().unwrap(), 1);
    Store::new(&path).drop_backup().unwrap();
    add(&at(&path, 11.0), "The dog is called Rex.");
    assert!(!backup(&path).exists());
    Store::new(&path).drop_backup().unwrap();
}

#[test]
fn what_is_forgotten_is_in_no_file() {
    let (_folder, path) = place();
    old(&path);
    let store = at(&path, 9.0);
    add(&store, "Ann lives in Porto.");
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
    add(&at(&path, 9.0), "Ann lives in Porto.");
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
    let first = add(&store, "The bike is red.");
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
    add(&store, "The bike is red.");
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
    add(&at(&path, 5.0), "The bike is red.");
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
    add(&at(&path, 5.0), "The bike is red.");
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
    add(&store, "The bike of Ann is red.");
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

fn texts(found: &[Memory]) -> Vec<&str> {
    found.iter().map(|memory| memory.text.as_str()).collect()
}

/// A store of `many` memories that all hold "zebra", then those of `more`, each a minute later.
fn herd(path: &Path, many: usize, more: &[&str]) {
    add(&at(path, 1.8e9), "The owner has a zebra number 0.");
    let mut db = Connection::open(path).unwrap();
    let all = db.transaction().unwrap();
    let texts = (1..many).map(|number| format!("The owner has a zebra number {number}."));
    for (minute, text) in texts
        .chain(more.iter().map(|&text| text.into()))
        .enumerate()
    {
        let time = 1.8e9 + 60.0 * (minute + 1) as f64;
        let put = "INSERT INTO memories(text, topics, same, saved, changed, outside)
                   VALUES (?1, '', ?2, ?3, ?3, 0)";
        all.execute(put, params![text, rules::same(&text), time])
            .unwrap();
    }
    all.commit().unwrap();
}

/// How many rows one call may read of a few thousand memories.
const FEW: usize = 1_000;

#[test]
fn a_call_reads_few_rows_however_many_memories_hold_a_word() {
    let (_folder, path) = place();
    let okapi = "The owner's okapi lives in Zurich.";
    herd(&path, 3_000, &[okapi]);
    let store = at(&path, 1.81e9);
    let words = "where does the okapi live, is it in Zurich near the zebra";

    let (found, rows, _) = counted(|| store.recall(words, true).unwrap());
    assert_eq!(texts(&found), [okapi]);
    assert!((1..FEW).contains(&rows), "{rows}");

    let (found, rows, _) = counted(|| store.search("okapi zebra", 8, 0).unwrap());
    assert_eq!(found[0].text, okapi);
    assert!((1..FEW).contains(&rows), "{rows}");

    let new = New {
        text: "The owner has a zebra called Stripes.",
        ..New::default()
    };
    let (saved, rows, _) = counted(|| store.save(new).unwrap());
    assert!(matches!(saved, Saved::New(_)), "{saved:?}");
    assert!((1..FEW).contains(&rows), "{rows}");
}

#[test]
fn words_too_common_to_read_whole_still_find_what_they_help_to_name() {
    let (_folder, path) = place();
    let okapi = "The owner keeps the okapi papers in Zurich.";
    let many = rank::SCAN_ROWS as usize + 1_000;
    herd(&path, many, &[okapi]);
    let store = at(&path, 1.81e9);

    let (found, rows, _) = counted(|| store.recall("zebra okapi Zurich", true).unwrap());
    assert_eq!(texts(&found), [okapi]);
    assert!(rows < FEW, "{rows}");
    assert_eq!(store.search("zebra okapi", 1, 0).unwrap()[0].text, okapi);
    let newest = [1, 2].map(|back| format!("The owner has a zebra number {}.", many - back));
    assert_eq!(texts(&store.search("zebra", 2, 0).unwrap()), newest);
    STEPS.set(0);
    assert!(store.recall("zebra", true).unwrap().is_empty());
    let steps = STEPS.get();
    assert!((100..many).contains(&steps), "{steps}");
}

#[test]
fn a_long_request_has_only_so_many_words_looked_up() {
    let (_folder, path) = place();
    let store = at(&path, 5.0);
    add(&store, "The owner's bike is red.");
    let long: String = (0..5_000).map(|number| format!("word{number} ")).collect();
    let (found, _, words) = counted(|| store.recall(&(long + "bike red"), true).unwrap());
    assert!(found.is_empty()); // two words in thousands do not bear on it
    assert!((1..=RECALL_WORDS).contains(&words), "{words}");
}

#[test]
fn a_full_store_takes_no_more() {
    let (_folder, path) = place();
    herd(&path, rules::KEPT, &[]);
    let store = at(&path, 1.9e9);
    let new = New {
        text: "The canoe is green.",
        separate: true,
        ..New::default()
    };
    assert!(matches!(store.save(new), Err(Error::Full)));
    assert_eq!(store.count().unwrap(), rules::KEPT as i64);
    store.forget(1, Read::default()).unwrap();
    assert!(matches!(store.save(new), Ok(Saved::New(_))));
}

#[test]
fn a_memory_corrected_while_a_request_recalls_it_is_given_as_read_and_not_noted() {
    let (_folder, path) = place();
    let store = at(&path, 5.0);
    add(&store, "The owner's bike is red.");
    let theirs = path.clone();
    let correct = move || {
        let new = New {
            text: "The owner's shed holds spades.",
            replaces: Some((1, Read::default())),
            ..New::default()
        };
        at(&theirs, 6.0).save(new).unwrap();
    };
    let found = meanwhile("found", correct, || {
        store.recall("what colour is my bike", true).unwrap()
    });
    assert_eq!(texts(&found), ["The owner's bike is red."]);
    let now = store.get(1).unwrap().unwrap();
    assert_eq!(
        (&*now.text, now.recalled.len()),
        ("The owner's shed holds spades.", 0)
    );
}

/// The private folder of a store can be reached by a link, as when it lies on another drive, or by a
/// path with dots in it.
#[cfg(unix)]
fn ways(folder: &Path) -> [PathBuf; 3] {
    fs::create_dir(folder.join("real")).unwrap();
    std::os::unix::fs::symlink("real", folder.join("link")).unwrap();
    ["real", "link", "real/../real"].map(|way| folder.join(way).join("state/memory.sqlite"))
}

#[cfg(unix)]
#[test]
fn a_store_is_used_through_a_link_to_its_folder() {
    let folder = tempfile::tempdir().unwrap();
    for (before, path) in ways(folder.path()).iter().enumerate() {
        let store = Store::new(path);
        assert_eq!(store.count().unwrap(), before as i64, "{path:?}");
        add(&store, &format!("Box {before} holds the screws."));
        assert_eq!(store.newest(8, 0).unwrap().len(), before + 1);
    }
}

#[cfg(unix)]
#[test]
fn a_file_put_in_the_place_of_the_checked_one_is_not_used() {
    for way in 0..3 {
        for link in [false, true] {
            let folder = tempfile::tempdir().unwrap();
            let path = ways(folder.path())[way].clone();
            let theirs = folder.path().join("other/state/memory.sqlite");
            add(&Store::new(&path), "The owner's bike is red.");
            add(&Store::new(&theirs), "Planted.");
            let before = fs::read(&theirs).unwrap();
            // Another request of the same process holds the right file.
            let held = fs::File::open(&path).unwrap();
            let (to, from) = (path.clone(), theirs.clone());
            let swap = move || {
                fs::rename(&to, to.with_file_name("aside")).unwrap();
                if link {
                    std::os::unix::fs::symlink(&from, &to).unwrap();
                } else {
                    fs::copy(&from, &to).unwrap();
                }
            };
            let found = meanwhile("checked", swap, || Store::new(&path).newest(8, 0));
            assert!(
                matches!(found, Err(Error::File(_))),
                "{way} {link}: {found:?}"
            );
            assert_eq!(fs::read(&theirs).unwrap(), before);
            drop(held);
        }
    }
}

/// A link to another store's file, or to any other file, at the name of the file or of one beside it.
#[cfg(unix)]
#[test]
fn a_link_at_the_file_or_beside_it_leads_nowhere() {
    use std::os::unix::fs::symlink;
    let copy = ".jarvis-before-first-change";
    for name in ["", copy, "-journal", "-wal", "-shm"] {
        for way in 0..3 {
            let folder = tempfile::tempdir().unwrap();
            let path = ways(folder.path())[way].clone();
            let theirs = folder.path().join("other/state/memory.sqlite");
            add(&Store::new(&theirs), "Not to be read or changed.");
            let before = fs::read(&theirs).unwrap();
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            if !name.is_empty() {
                old(&path);
            }
            let link = PathBuf::from(format!("{}{name}", path.display()));
            symlink(&theirs, &link).unwrap();
            let store = Store::new(&path);
            let new = New {
                text: "The canoe is green.",
                ..New::default()
            };
            let (read, saved) = (store.newest(8, 0), store.save(new));
            let all = format!("{name} {way}: {read:?} {saved:?}");
            assert_eq!(fs::read(&theirs).unwrap(), before, "{all}");
            assert!(!all.contains("Not to be read"), "{all}");
            if name == copy {
                // It is no copy of ours, so it stays, and there is none.
                assert!(saved.is_ok() && link.is_symlink());
                assert!(store.drop_backup().is_err() && link.is_symlink());
            } else if name != "-shm" {
                assert!(matches!(read, Err(Error::File(_))), "{all}");
                assert!(matches!(saved, Err(Error::File(_))), "{all}");
            }
        }
    }
}

/// The folder is looked up once: what is forgotten is gone from where it was, its copy too, and
/// nothing is done in the folder that the link leads to by then.
#[cfg(unix)]
#[test]
fn a_link_turned_in_the_middle_of_a_call_changes_nothing_of_it() {
    for point in ["before", "checked"] {
        let folder = tempfile::tempdir().unwrap();
        let [first, link, _] = ways(folder.path());
        let second = folder.path().join("second/state/memory.sqlite");
        for path in [&first, &second] {
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            old(path);
            add(&at(path, 6.0), "The canoe is green."); // this makes the copy
            assert!(backup(path).exists());
        }
        let kept = [&second, &backup(&second)].map(|file| fs::read(file).unwrap());
        let store = Store::new(&link);
        let name = folder.path().join("link");
        let turn = move || {
            fs::remove_file(&name).unwrap();
            std::os::unix::fs::symlink("second", &name).unwrap();
        };
        if point == "before" {
            turn();
            store.forget(1, Read::default()).unwrap();
        } else {
            meanwhile(point, turn, || store.forget(1, Read::default()).unwrap());
        }
        store.drop_backup().unwrap();
        assert!(!backup(&first).exists());
        assert_eq!(
            texts(&Store::new(&first).newest(8, 0).unwrap()),
            ["The canoe is green."]
        );
        let now = [&second, &backup(&second)].map(|file| fs::read(file).unwrap());
        assert!(now == kept, "{point}");
    }
}

/// A store, and what says that nobody waits for its calls any more.
fn stoppable(path: &Path) -> (Store<'static>, Arc<AtomicBool>) {
    let mut store = at(path, 1.81e9);
    let over = Arc::new(AtomicBool::new(false));
    let stop = over.clone();
    store.stop = Some(Arc::new(move || stop.load(Ordering::Relaxed)));
    (store, over)
}

#[test]
fn a_call_that_nobody_waits_for_ends_and_changes_nothing() {
    let (_folder, path) = place();
    herd(&path, 3_000, &["The owner's okapi lives in Zurich."]);
    let (store, over) = stoppable(&path);
    let before = fs::read(&path).unwrap();
    over.store(true, Ordering::Relaxed);
    let words = "where does the okapi live, is it in Zurich near the zebra";
    let whole = Arc::new(AtomicBool::new(false));
    let done = whole.clone();
    let end = move || done.store(true, Ordering::Relaxed);
    let found = meanwhile("done", end, || store.recall(words, true));
    assert!(matches!(found, Err(Error::Stopped)));
    assert!(
        !whole.load(Ordering::Relaxed),
        "it did all of the work first"
    );
    let new = New {
        text: "The canoe is green.",
        ..New::default()
    };
    assert!(matches!(store.save(new), Err(Error::Stopped)));
    assert!(matches!(
        store.forget(1, Read::default()),
        Err(Error::Stopped)
    ));
    assert!(matches!(store.clear(), Err(Error::Stopped)));
    assert_eq!(fs::read(&path).unwrap(), before);

    over.store(false, Ordering::Relaxed);
    assert_eq!(store.recall(words, true).unwrap().len(), 1);
}

/// The request went on without its memories, so it did not use them.
#[test]
fn a_recall_given_up_after_it_found_something_notes_no_use() {
    let (_folder, path) = place();
    add(&at(&path, 5.0), "The owner's bike is red.");
    let (store, over) = stoppable(&path);
    let end = {
        let over = over.clone();
        move || over.store(true, Ordering::Relaxed)
    };
    let words = "what colour is my bike";
    let found = meanwhile("found", end, || store.recall(words, true));
    assert_eq!(found.unwrap().len(), 1);
    let kept = Store::new(&path).get(1).unwrap().unwrap();
    assert!(kept.recalled.is_empty());
    over.store(false, Ordering::Relaxed);
    store.recall(words, true).unwrap();
    assert_eq!(store.get(1).unwrap().unwrap().recalled.len(), 1);
}

#[test]
fn a_call_ended_while_another_program_has_the_file_says_so() {
    let (_folder, path) = place();
    add(&at(&path, 5.0), "The owner's bike is red.");
    let (mut store, over) = stoppable(&path);
    store.wait = Duration::from_millis(50);
    let other = Connection::open(&path).unwrap();
    other.execute_batch("BEGIN IMMEDIATE").unwrap();
    assert!(matches!(store.clear(), Err(Error::File(_))));
    over.store(true, Ordering::Relaxed);
    assert!(matches!(store.clear(), Err(Error::Stopped)));
    drop(other);
    assert_eq!(Store::new(&path).count().unwrap(), 1);
}

#[test]
fn a_change_is_made_whole_or_not_at_all_when_its_request_ends() {
    let (_folder, path) = place();
    add(&at(&path, 5.0), "The owner's bike is red.");
    let (store, over) = stoppable(&path);
    // All is written but not yet for good.
    let end = {
        let over = over.clone();
        move || over.store(true, Ordering::Relaxed)
    };
    let cleared = meanwhile("done", end, || store.clear());
    assert!(matches!(cleared, Err(Error::Stopped)));
    let again = Store::new(&path);
    assert_eq!(
        texts(&again.newest(8, 0).unwrap()),
        ["The owner's bike is red."]
    );
    let files = fs::read_dir(path.parent().unwrap()).unwrap().count();
    assert_eq!(files, 1, "no journal is left");
    over.store(false, Ordering::Relaxed);
    assert_eq!(store.clear().unwrap(), 1);
}

#[test]
fn a_call_waits_for_another_program_only_as_long_as_it_is_told() {
    let (_folder, path) = place();
    add(&at(&path, 5.0), "The owner's bike is red.");
    let other = Connection::open(&path).unwrap();
    other.execute_batch("BEGIN EXCLUSIVE").unwrap();
    let mut store = at(&path, 6.0);
    store.wait = Duration::from_millis(50);
    let start = std::time::Instant::now();
    assert!(matches!(
        store.recall("what colour is my bike", true),
        Err(Error::File(_))
    ));
    assert!(start.elapsed() < WAIT);
}
