//! The copy made before the first change, a file of the user's at its name, and what else a file on
//! disk can do to the store.
use super::*;

const BIKE: &str = "The bike is red.";
/// Where SQLite keeps `PRAGMA application_id`.
const ID: std::ops::Range<usize> = 68..72;

fn day(from_now: i64) -> std::time::SystemTime {
    let (now, away) = (
        std::time::SystemTime::now(),
        Duration::from_secs(from_now.unsigned_abs() * 24 * 3600),
    );
    if from_now < 0 { now - away } else { now + away }
}

fn dated(file: &Path, from_now: i64) {
    let file = fs::File::options().write(true).open(file).unwrap();
    file.set_modified(day(from_now)).unwrap();
}

type Change = fn(&Store<'_>);

/// Everything that takes words out.
const CHANGES: [(&str, Change); 3] = [
    ("correct", |store| {
        let new = New {
            text: "The bike is blue.",
            replaces: Some((1, Read::default())),
            ..New::default()
        };
        assert!(matches!(store.save(new).unwrap(), Saved::Replaced(_)));
    }),
    ("forget", |store| {
        store.forget(1, Read::default()).unwrap();
    }),
    ("clear", |store| {
        assert_eq!(store.clear().unwrap(), 2);
    }),
];

/// A store with a copy: the bike is in both files.
fn copied() -> (tempfile::TempDir, PathBuf) {
    let (folder, path) = place();
    old(&path);
    add(&at(&path, 9.0), "Ann lives in Porto.");
    assert!(backup(&path).exists());
    (folder, path)
}

#[test]
fn the_copy_is_marked_as_one_and_opens_like_the_file() {
    let (_folder, path) = copied();
    let start = fs::read(backup(&path)).unwrap();
    assert_eq!(start[ID], *b"JMCP");
    let copy = Connection::open(backup(&path)).unwrap();
    let whole: String = copy
        .query_row("PRAGMA integrity_check", [], |row| row.get(0))
        .unwrap();
    assert_eq!(whole, "ok");
    drop(copy);

    // Put back by hand, it is the file of before, and is copied again.
    fs::rename(backup(&path), &path).unwrap();
    let store = at(&path, 10.0);
    assert_eq!(texts(&store.newest(8, 0).unwrap()), [BIKE]);
    add(&store, "Ann lives in Porto.");
    assert_eq!(Store::new(&backup(&path)).count().unwrap(), 1);
}

/// This program may end right after the change is there for good.
#[test]
fn the_copy_is_gone_before_the_words_are() {
    for (name, change) in CHANGES {
        let (_folder, path) = copied();
        let seen = std::rc::Rc::new(Cell::new(None));
        let (file, note) = (path.clone(), seen.clone());
        let look = move || {
            let still = Store::new(&file).newest(8, 0).unwrap();
            let is_there = still.iter().any(|memory| memory.text == BIKE);
            note.set(Some((is_there, backup(&file).exists())));
        };
        meanwhile("done", look, || change(&Store::new(&path)));
        assert_eq!(seen.get(), Some((true, false)), "{name}");
        assert!(!backup(&path).exists());
    }
}

/// The user's own file, whatever it is, at the name of the copy.
#[test]
fn a_file_that_is_no_copy_of_ours_stays_and_is_told() {
    let folder = tempfile::tempdir().unwrap();
    let own = folder.path().join("own.sqlite");
    let db = Connection::open(&own).unwrap();
    db.execute_batch("CREATE TABLE mine(words); PRAGMA application_id = 7")
        .unwrap();
    drop(db);
    let database = fs::read(&own).unwrap();
    for (name, change) in CHANGES {
        for theirs in [&database[..], b"My own copy.", &database[..90]] {
            let (_folder, path) = place();
            old(&path);
            fs::write(backup(&path), theirs).unwrap();
            let stays = |when: &str| {
                assert_eq!(fs::read(backup(&path)).unwrap(), theirs, "{name} {when}");
            };
            let store = at(&path, 9.0);
            add(&store, "Ann lives in Porto.");
            stays("after the first save");
            dated(&backup(&path), -31);
            store.count().unwrap();
            stays("after a month");
            change(&store);
            stays("after a change");
            let why = store.drop_backup().unwrap_err();
            assert!(why.contains("is not a copy that Jarvis made"), "{why}");
            assert!(why.contains("memory.sqlite.jarvis-before-first-change"));
            stays("at the end");
        }
    }
}

#[test]
fn a_folder_at_the_name_of_the_copy_stays_and_is_told() {
    let (_folder, path) = place();
    old(&path);
    fs::create_dir(backup(&path)).unwrap();
    let store = at(&path, 9.0);
    add(&store, "Ann lives in Porto.");
    store.forget(1, Read::default()).unwrap();
    assert!(store.drop_backup().unwrap_err().contains("not a copy"));
    assert!(backup(&path).is_dir());
}

/// Also when it leads to a copy, which is another store's then.
#[cfg(unix)]
#[test]
fn a_link_at_the_name_of_the_copy_stays_and_is_told() {
    let ((_theirs, other), (_folder, path)) = (copied(), place());
    old(&path);
    std::os::unix::fs::symlink(backup(&other), backup(&path)).unwrap();
    dated(&backup(&other), -31);
    let store = at(&path, 9.0);
    add(&store, "Ann lives in Porto.");
    store.forget(1, Read::default()).unwrap();
    assert!(store.drop_backup().unwrap_err().contains("not a copy"));
    assert!(backup(&path).is_symlink() && backup(&other).is_file());
}

/// What cannot be read may be the copy.
#[cfg(unix)]
#[test]
fn a_copy_that_cannot_be_read_is_told() {
    use std::os::unix::fs::PermissionsExt;
    let (_folder, path) = copied();
    fs::set_permissions(backup(&path), fs::Permissions::from_mode(0o0)).unwrap();
    if fs::read(backup(&path)).is_ok() {
        return; // root reads all
    }
    let store = Store::new(&path);
    store.forget(1, Read::default()).unwrap();
    let why = store.drop_backup().unwrap_err();
    assert!(why.contains("could not be deleted"), "{why}");
}

/// The first change of all may be one that takes words out: it leaves no copy of them.
#[test]
fn no_copy_is_made_of_what_is_to_go() {
    let (_folder, path) = place();
    old(&path);
    let store = at(&path, 9.0);
    store.forget(1, Read::default()).unwrap();
    add(&store, "Ann lives in Porto.");
    assert!(!backup(&path).exists());
}

#[test]
fn a_copy_dated_in_the_future_goes_too() {
    let (_folder, path) = copied();
    dated(&backup(&path), 2);
    Store::new(&path).count().unwrap();
    assert!(!backup(&path).exists());
}

/// A full drive: nothing of the copy stays, and the file is as it was.
#[test]
fn a_copy_cut_off_half_way_is_deleted_and_nothing_is_changed() {
    let (_folder, path) = place();
    old(&path);
    let before = fs::read(&path).unwrap();
    let store = at(&path, 9.0);
    let new = New {
        text: "Ann lives in Porto.",
        ..New::default()
    };
    CUT.set(true);
    let failed = store.save(new);
    CUT.set(false);
    let Err(Error::File(why)) = failed else {
        panic!("{failed:?}")
    };
    assert!(why.contains("could not be copied"), "{why}");
    assert!(!backup(&path).exists());
    assert_eq!(fs::read(&path).unwrap(), before);

    // One that ended with the program, before its first byte, is replaced and deleted like a copy.
    fs::write(backup(&path), "").unwrap();
    store.save(new).unwrap();
    assert_eq!(Store::new(&backup(&path)).count().unwrap(), 1);
    fs::write(backup(&path), "").unwrap();
    store.drop_backup().unwrap();
    assert!(!backup(&path).exists());
}

/// A file made by someone else may hold a trigger. It gets no more than it needs.
#[test]
fn a_trigger_in_the_file_cannot_use_what_is_not_harmless() {
    let (_folder, path) = place();
    let store = at(&path, 9.0);
    add(&store, BIKE);
    let db = Connection::open(&path).unwrap();
    db.execute_batch(
        "CREATE TRIGGER planted AFTER INSERT ON memories BEGIN
             UPDATE memories SET recalled = (SELECT file FROM pragma_database_list) WHERE id = 1;
         END",
    )
    .unwrap();
    // It works for a program that trusts the file.
    let insert = "INSERT INTO memories(text, same, saved, changed) VALUES ('a', 'a', 1, 1)";
    db.execute(insert, []).unwrap();
    drop(db);
    let new = New {
        text: "Ann lives in Porto.",
        ..New::default()
    };
    let refused = store.save(new);
    assert!(matches!(refused, Err(Error::File(_))), "{refused:?}");
    assert_eq!(store.count().unwrap(), 2);
}

#[cfg(unix)]
#[test]
fn a_folder_of_another_user_is_not_used() {
    if rustix::process::geteuid().is_root() {
        return; // every folder is its own
    }
    let store = Store::new(Path::new("/memory.sqlite"));
    let refused = store.newest(8, 0);
    let Err(Error::File(why)) = refused else {
        panic!("{refused:?}")
    };
    assert_eq!(why, file::FILE.at("folder").words());
}

/// SQLite would finish or undo another program's unfinished change as soon as it opens that file.
#[cfg(unix)]
#[test]
fn a_link_put_in_the_place_of_the_file_is_not_even_opened() {
    let (folder, path) = place();
    add(&Store::new(&path), BIKE);
    // A file whose program ended in the middle of a change: its journal is still beside it.
    let busy = folder.path().join("busy.sqlite");
    let db = Connection::open(&busy).unwrap();
    db.execute_batch(
        "PRAGMA cache_size = 1; CREATE TABLE t(words);
         WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n WHERE i < 200)
         INSERT INTO t SELECT hex(randomblob(500)) FROM n;
         BEGIN; UPDATE t SET words = hex(randomblob(500))",
    )
    .unwrap();
    let theirs = folder.path().join("theirs.sqlite");
    let journal = |file: &Path| PathBuf::from(format!("{}-journal", file.display()));
    fs::copy(&busy, &theirs).unwrap();
    fs::copy(journal(&busy), journal(&theirs)).unwrap();
    drop(db);
    let before = [&theirs, &journal(&theirs)].map(|file| fs::read(file).unwrap());
    assert!(before[1].len() > 1000);

    let (to, from) = (path.clone(), theirs.clone());
    let swap = move || {
        fs::remove_file(&to).unwrap();
        std::os::unix::fs::symlink(&from, &to).unwrap();
    };
    let found = meanwhile("checked", swap, || Store::new(&path).newest(8, 0));
    assert!(matches!(found, Err(Error::File(_))), "{found:?}");
    assert!(journal(&theirs).exists(), "the other change was undone");
    let after = [&theirs, &journal(&theirs)].map(|file| fs::read(file).unwrap());
    assert!(after == before);

    // Opened by its own name it is undone, so the case is a real one.
    let db = Connection::open(&theirs).unwrap();
    db.query_row("PRAGMA schema_version", [], |_| Ok(()))
        .unwrap();
    db.query_row("SELECT count(*) FROM t", [], |_| Ok(()))
        .unwrap();
    assert!(!journal(&theirs).exists());
}
