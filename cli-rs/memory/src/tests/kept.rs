//! What is kept, corrected, found and recalled, as `tests/test_longterm_store.py` holds the store in
//! Python to it.
use super::*;

const START: f64 = 1.8e9; // 2027-01-15 08:00 UTC
const DAY: f64 = 86_400.0;
const TUESDAYS: &str = "The bins are collected on Tuesdays.";
const FRIDAYS: &str = "The bins are collected on Fridays.";
const BIKE: &str = "The owner's bike is red.";

fn save(store: &Store<'_>, text: &str) -> Saved {
    let new = New {
        text,
        ..New::default()
    };
    store.save(new).unwrap()
}

fn topics(topics: &[&str]) -> Vec<String> {
    topics.iter().map(|&topic| topic.into()).collect()
}

/// The first memory, kept with the words and topics of `old`, once it is corrected.
fn corrected(old: (&str, &[&str], bool), new: (&str, Option<&[&str]>, bool)) -> Memory {
    let (_folder, path) = place();
    let store = at(&path, START);
    let (first, second) = (topics(old.1), new.1.map(topics));
    let kept = New {
        text: old.0,
        topics: Some(&first),
        outside: old.2,
        ..New::default()
    };
    assert!(matches!(store.save(kept), Ok(Saved::New(_))));
    let change = New {
        text: new.0,
        topics: second.as_deref(),
        outside: new.2,
        replaces: Some((1, Read::default())),
        separate: false,
    };
    let Saved::Replaced(memory) = store.save(change).unwrap() else {
        panic!("{new:?}")
    };
    assert_eq!(store.get(1).unwrap().as_ref(), Some(&memory));
    memory
}

#[test]
fn a_mark_goes_only_with_every_word_that_was_saved_beside_outside_text() {
    let rubbish: &[&str] = &["rubbish"];
    for (old, new, stays) in [
        // The old topics stay, so a word from then does.
        ((TUESDAYS, rubbish, true), (FRIDAYS, None, false), true),
        // The same words in another case.
        (
            (TUESDAYS, &[][..], true),
            (
                "the bins are collected on tuesdays",
                Some(&["rubbish"][..]),
                false,
            ),
            true,
        ),
        // An old topic is given again.
        (
            (TUESDAYS, &["Rubbish", "bins"][..], true),
            (FRIDAYS, Some(&["waste", "rubbish"][..]), false),
            true,
        ),
        // The request itself holds outside text.
        (
            (TUESDAYS, rubbish, false),
            (FRIDAYS, Some(&["waste"][..]), true),
            true,
        ),
        // Nothing of the old one is left.
        (
            (TUESDAYS, rubbish, true),
            (FRIDAYS, Some(&["waste"][..]), false),
            false,
        ),
        (
            (TUESDAYS, rubbish, true),
            (FRIDAYS, Some(&[][..]), false),
            false,
        ),
        ((TUESDAYS, &[][..], true), (FRIDAYS, None, false), false),
    ] {
        let kept = corrected(old, new);
        assert_eq!(kept.outside, stays, "{old:?} {new:?}");
        assert_eq!(
            kept.topics,
            topics(new.1.unwrap_or(old.1)),
            "{old:?} {new:?}"
        );
    }
}

#[test]
fn a_memory_saved_beside_outside_text_is_marked() {
    let (_folder, path) = place();
    let store = at(&path, START);
    let new = New {
        text: TUESDAYS,
        outside: true,
        ..New::default()
    };
    store.save(new).unwrap();
    assert!(store.get(1).unwrap().unwrap().outside);
    assert!(texts(&store.recall("when are the bins collected", false).unwrap()).is_empty());
    let found = store.recall("when are the bins collected", true).unwrap();
    assert_eq!(texts(&found), [TUESDAYS]);
}

#[test]
fn a_correction_keeps_the_number_and_the_day_it_was_saved() {
    let (_folder, path) = place();
    let (old, new) = (
        "Ann has her birthday on 3 May.",
        "Ann has her birthday on 4 May.",
    );
    save(&at(&path, START), old);
    let store = at(&path, START + DAY);
    let change = New {
        text: new,
        replaces: Some((1, Read::default())),
        ..New::default()
    };
    let Saved::Replaced(kept) = store.save(change).unwrap() else {
        panic!("it was not replaced")
    };
    let when = (kept.saved, kept.changed);
    assert_eq!((kept.id, when, kept.revision), (1, (START, START + DAY), 2));
    assert_eq!(texts(&store.newest(8, 0).unwrap()), [new]);
    // The index has the new words and no longer the old ones.
    assert_eq!(texts(&store.search("4 May birthday", 8, 0).unwrap()), [new]);
    let data = fs::read(&path).unwrap();
    assert!(!data.windows(5).any(|part| part == b"3 May"));
}

#[test]
fn a_correction_that_cannot_be_made_changes_nothing() {
    let (_folder, path) = place();
    let store = at(&path, START);
    save(&store, BIKE);
    save(&store, "The owner's kettle is copper.");
    let before = store.newest(8, 0).unwrap();
    let change = |text, id, revision| {
        let read = Read {
            revision,
            stamp: None,
        };
        let new = New {
            text,
            replaces: Some((id, read)),
            ..New::default()
        };
        store.save(new)
    };
    let green = "The owner's bike is green.";
    assert!(matches!(change(green, 7, None), Err(Error::Missing(7))));
    assert!(matches!(change(green, 1, Some(4)), Err(Error::Changed(1))));
    let card = "The owner's card is 4111 1111 1111 1111.";
    assert!(matches!(change(card, 1, None), Err(Error::Secret(_))));
    assert_eq!(store.newest(8, 0).unwrap(), before);
    // Another memory says it already, which counts as a use of that one.
    assert!(matches!(change(BIKE, 2, None), Ok(Saved::Known(kept)) if kept.id == 1));
    let now = store.newest(8, 0).unwrap();
    assert_eq!((texts(&now), now[0].revision), (texts(&before), 1));
}

#[test]
fn a_change_is_refused_for_another_memory_that_has_the_number() {
    for (text, topic) in [
        ("The owner's kettle is copper.", "cycling"),
        (BIKE, "garage"),
    ] {
        let (_folder, path) = place();
        let kept = |now, text, topic| {
            let topics = topics(&[topic]);
            let new = New {
                text,
                topics: Some(&topics),
                ..New::default()
            };
            at(&path, now).save(new).unwrap();
        };
        kept(START, BIKE, "cycling");
        let store = at(&path, START + DAY);
        let stamp = store.get(1).unwrap().unwrap().stamp();
        fs::remove_file(&path).unwrap(); // everything was forgotten meanwhile
        kept(START + DAY, text, topic); // with the same number and revision

        let read = Read {
            revision: Some(1),
            stamp: Some(&stamp),
        };
        let new = New {
            text: "The owner's bike is green.",
            replaces: Some((1, read)),
            ..New::default()
        };
        assert!(matches!(store.forget(1, read), Err(Error::Changed(1))));
        assert!(matches!(store.save(new), Err(Error::Changed(1))));
        assert_eq!(texts(&store.newest(8, 0).unwrap()), [text]);
    }
}

#[test]
fn a_use_does_not_make_a_memory_another() {
    let (_folder, path) = place();
    let store = at(&path, START);
    save(&store, BIKE);
    let stamp = store.get(1).unwrap().unwrap().stamp();
    let bike = "what colour is my bike";
    assert_eq!(texts(&store.recall(bike, true).unwrap()), [BIKE]);
    assert_eq!(store.get(1).unwrap().unwrap().recalled.len(), 1);
    let read = Read {
        revision: Some(1),
        stamp: Some(&stamp),
    };
    assert_eq!(store.forget(1, read).unwrap().id, 1);
}

#[test]
fn what_was_said_before_is_kept_once_and_that_counts_as_a_use() {
    let sister = "The owner's sister is called Ann.";
    for again in [
        sister,
        "the owner's  sister is called ann",
        "The Owner's sister is called Ann!",
    ] {
        let (_folder, path) = place();
        save(&at(&path, START), sister);
        let store = at(&path, START + 3.0 * DAY);
        assert!(matches!(save(&store, again), Saved::Known(kept) if kept.id == 1));
        assert_eq!(store.get(1).unwrap().unwrap().recalled, ["2027-01-18"]);
        assert_eq!(store.count().unwrap(), 1);
    }
}

#[test]
fn what_is_close_to_a_memory_is_kept_only_when_both_are_wanted() {
    let (_folder, path) = place();
    let store = at(&path, START);
    let (third, fourth) = (
        "The owner's sister Ann has her birthday on 3 May.",
        "The owner's sister Ann has her birthday on 4 May.",
    );
    save(&store, third);
    save(&store, BIKE);
    let Saved::Similar(close) = save(&store, fourth) else {
        panic!("it was kept")
    };
    assert_eq!(texts(&close), [third]);
    assert_eq!(store.count().unwrap(), 2);
    add(&store, fourth);
    // All of this is in a memory that says much more.
    let much = "The bookcase from Porto holds atlases, sheet music, old letters and a brass globe.";
    add(&store, much);
    assert!(matches!(
        save(&store, "The bookcase is from Porto."),
        Saved::New(_)
    ));
    // These share only the words that such sentences have.
    assert!(matches!(
        save(&store, "The owner's dog is called Rex."),
        Saved::New(_)
    ));
    assert!(matches!(
        save(&store, "The owner's sister is called Eve."),
        Saved::New(_)
    ));
}

#[test]
fn what_has_no_words_or_holds_a_secret_is_not_kept() {
    let (folder, path) = place();
    let store = at(&path, START);
    let long = "x".repeat(301);
    for text in [
        "",
        "   ",
        "\n\t",
        &long,
        "?!",
        "...",
        "- - -",
        "\u{2122}",
        "\u{2026} \u{a9}",
    ] {
        let new = New {
            text,
            ..New::default()
        };
        assert!(matches!(store.save(new), Err(Error::Text(_))), "{text}");
    }
    let key = topics(&["sk-abcdefghijklmnopqrstuvwxyz012345"]);
    for separate in [false, true] {
        for (text, topics) in [
            ("The owner's card is 4111 1111 1111 1111.", None),
            ("The owner has a spare key.", Some(&*key)),
        ] {
            let new = New {
                text,
                topics,
                separate,
                ..New::default()
            };
            assert!(matches!(store.save(new), Err(Error::Secret(_))), "{text}");
        }
    }
    assert_eq!(fs::read_dir(folder.path()).unwrap().count(), 0);
}

#[test]
fn a_number_is_never_used_again() {
    let (_folder, path) = place();
    let store = at(&path, START);
    assert_eq!(add(&store, BIKE).id, 1);
    store.forget(1, Read::default()).unwrap();
    assert_eq!(add(&store, "The owner's car is blue.").id, 2);
    assert_eq!(store.clear().unwrap(), 1);
    assert_eq!(add(&store, BIKE).id, 3);
}

#[test]
fn what_is_cleared_or_forgotten_is_found_no_more() {
    let (_folder, path) = place();
    let store = at(&path, START);
    save(&store, BIKE);
    let pets = topics(&["quokkapet"]);
    let marmoset = New {
        text: "The owner keeps a zanzibarian marmoset.",
        topics: Some(&pets),
        ..New::default()
    };
    let words = ["marmoset", "zanzibarian", "quokkapet"];
    for clear in [false, true] {
        let Saved::New(kept) = store.save(marmoset).unwrap() else {
            panic!("it was not kept")
        };
        for word in words {
            assert_eq!(store.search(word, 8, 0).unwrap().len(), 1, "{word}");
        }
        if clear {
            assert_eq!(store.clear().unwrap(), 2);
        } else {
            store.forget(kept.id, Read::default()).unwrap();
        }
        for file in fs::read_dir(path.parent().unwrap()).unwrap() {
            let data = fs::read(file.unwrap().path()).unwrap().to_ascii_lowercase();
            for word in words {
                assert!(!data.windows(word.len()).any(|part| part == word.as_bytes()));
            }
        }
        for word in words {
            assert!(store.search(word, 8, 0).unwrap().is_empty(), "{word}");
        }
    }
    assert_eq!(store.count().unwrap(), 0);
}

fn family(store: &Store<'_>) {
    for text in [
        "The owner's sister is called Ann.",
        "The owner's sister Ann lives in Leeds.",
        BIKE,
        "The owner's dentist is Dr Patel on Mill Road.",
        "The owner's wifi network is called Greenhouse.",
        "The owner prefers window seats on trains.",
        "The owner's car is a blue estate.",
        "The owner's mother's birthday is 9 August.",
        "The owner takes oat milk in coffee.",
        "The owner's landlord is called Mr Okafor.",
    ] {
        add(store, text);
    }
}

#[test]
fn a_search_puts_what_shares_the_rarer_words_first() {
    let (_folder, path) = place();
    let store = at(&path, START);
    family(&store);
    let ask = "where does the owner's sister live, in Leeds?";
    let found = store.search(ask, 8, 0).unwrap();
    let found = texts(&found);
    assert_eq!(found[0], "The owner's sister Ann lives in Leeds.");
    assert!(found.contains(&"The owner's sister is called Ann."));
    assert!(!found.contains(&BIKE)); // it shares only words that every memory has
}

#[test]
fn the_newest_come_first_in_pages() {
    let (_folder, path) = place();
    let texts_of = [
        "The owner has a kettle.",
        "The owner has a ladder.",
        "The owner has a violin.",
    ];
    for (days, text) in texts_of.into_iter().enumerate() {
        add(&at(&path, START + DAY * days as f64), text);
    }
    let store = at(&path, START + 9.0 * DAY);
    let [kettle, ladder, violin] = texts_of;
    assert_eq!(texts(&store.newest(2, 0).unwrap()), [violin, ladder]);
    assert_eq!(texts(&store.newest(2, 2).unwrap()), [kettle]);
    assert_eq!(texts(&store.search("", 2, 0).unwrap()), [violin, ladder]);
}

#[test]
fn a_search_reaches_only_so_many_memories() {
    let (_folder, path) = place();
    let many = rules::SEARCH_DEPTH + 500;
    herd(&path, many, &[]);
    let store = at(&path, 1.81e9);
    let found = store.search("zebra", 10_000, 0).unwrap();
    assert_eq!(found.len(), rules::SEARCH_DEPTH);
    let newest = format!("The owner has a zebra number {}.", many - 1);
    assert_eq!(found[0].text, newest);
    let beyond = store.search("zebra", 5, rules::SEARCH_DEPTH).unwrap();
    assert!(beyond.is_empty());
}

#[test]
fn a_recall_gives_only_what_bears_on_the_words() {
    let (_folder, path) = place();
    let store = at(&path, START);
    family(&store);
    let recalled = |words| store.recall(words, true).unwrap();
    let birthday = recalled("when is my mother's birthday again");
    assert_eq!(
        texts(&birthday),
        ["The owner's mother's birthday is 9 August."]
    );
    for other in [
        "pause the music and turn the volume down a bit",
        "what is the weather like tomorrow",
        "",
    ] {
        assert!(recalled(other).is_empty(), "{other}");
    }
}

#[test]
fn a_word_that_most_memories_hold_recalls_none_of_them() {
    let (_folder, path) = place();
    let store = at(&path, START);
    for thing in [
        "kettle", "ladder", "violin", "canoe", "tent", "lathe", "easel", "anvil",
    ] {
        for colour in ["red", "blue", "green"] {
            let text = format!("The owner's {colour} {thing} is in the loft.");
            add(&store, &text);
        }
    }
    let recalled = |words| store.recall(words, true).unwrap();
    assert!(recalled("who is the owner of this repository").is_empty());
    assert!(recalled("is the loft insulated").is_empty());
    let canoe = recalled("where is the green canoe");
    assert_eq!(texts(&canoe), ["The owner's green canoe is in the loft."]);
}

#[test]
fn a_memory_with_two_forms_of_a_word_counts_once() {
    let (_folder, path) = place();
    let store = at(&path, START);
    let bikes = "The owner's bike and bikes are red.";
    for text in [
        bikes,
        "The owner has a violin.",
        "The owner has a kettle.",
        "The owner has a ladder.",
    ] {
        add(&store, text);
    }
    let found = store.recall("what colour is the bike", true).unwrap();
    assert_eq!(texts(&found), [bikes]);
    let held = |db: &Connection| rank::words(db, &["bike".into()], false);
    let held = file::open(&path, Use::Read, WAIT, held).unwrap().unwrap();
    assert_eq!(held[0].holders, 1);
}

#[test]
fn a_recall_gives_only_so_many_memories_and_characters() {
    let (_folder, path) = place();
    let store = at(&path, START);
    for number in 0..8 {
        let marrows = "marrows ".repeat(30);
        let text = format!("The owner's allotment plot {number} grows {marrows}.");
        add(&store, &text);
    }
    add(&store, BIKE);
    let found = store
        .recall("what grows on the allotment plot", true)
        .unwrap();
    let long: usize = found.iter().map(|memory| memory.text.chars().count()).sum();
    assert!((1..RECALL_ITEMS).contains(&found.len()), "{}", found.len());
    assert!(long <= RECALL_CHARACTERS, "{long}");
    // Short ones are held to the number alone.
    let (_folder, path) = place();
    let store = at(&path, START);
    family(&store);
    for pond in ["Mill", "Church", "Duck", "Long"] {
        add(&store, &format!("{pond} pond has newts."));
    }
    let found = store.recall("newts in the pond", true).unwrap();
    assert_eq!(found.len(), RECALL_ITEMS);
}

#[test]
fn the_days_of_use_are_noted_once_each_and_only_the_last_ones_stay() {
    let (_folder, path) = place();
    family(&at(&path, START));
    let days = rules::DAYS_OF_USE + 4;
    for day in 0..days {
        for hour in [0.0, 3_600.0] {
            let store = at(&path, START + DAY * day as f64 + hour);
            store.recall("when is my mother's birthday", true).unwrap();
        }
    }
    let store = at(&path, START);
    let used = &store.search("mother birthday", 1, 0).unwrap()[0].recalled;
    assert_eq!(used.len(), rules::DAYS_OF_USE);
    assert!(used.is_sorted());
    assert_eq!(*used.last().unwrap(), day(START + DAY * (days - 1) as f64));
    assert!(store.search("bike", 1, 0).unwrap()[0].recalled.is_empty());
}

#[test]
fn among_equals_the_one_used_most_lately_comes_first() {
    let (_folder, path) = place();
    let shed = "The owner's allotment has a shed.";
    add(&at(&path, START), shed);
    add(&at(&path, START + DAY), "The owner's allotment has a pond.");
    let first = |days: f64| {
        let store = at(&path, START + days * DAY);
        let found = store.recall("tell me about my allotment", true).unwrap();
        found[0].text.clone()
    };
    let before = fs::read(&path).unwrap();
    assert_eq!(first(31.0), "The owner's allotment has a pond.");
    fs::write(&path, before).unwrap(); // as if that was not asked
    let store = at(&path, START + 31.0 * DAY);
    assert_eq!(
        texts(&store.recall("is the shed locked", true).unwrap()),
        [shed]
    );
    assert_eq!(first(32.0), shed);
}

#[test]
fn what_was_not_used_for_a_while_is_listed() {
    let (_folder, path) = place();
    save(&at(&path, START), BIKE);
    save(
        &at(&path, START),
        "The owner's mother's birthday is 9 August.",
    );
    let store = at(&path, START + 200.0 * DAY);
    store.recall("when is my mother's birthday", true).unwrap();
    save(&store, "The owner's car is a blue estate.");
    assert_eq!(texts(&store.unused(180).unwrap()), [BIKE]);
    assert!(store.unused(365).unwrap().is_empty());
}

/// The invented set that ADR 0040 chose the limits of a recall by. These are the shares reached then.
#[test]
fn a_recall_keeps_to_its_measured_share_of_each_kind() {
    // Read when the test runs: the client's crates hold no file from outside (`test_native_client.py`).
    let set =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/longterm/recall.json");
    let set: Value = serde_json::from_slice(&fs::read(set).unwrap()).unwrap();
    let (_folder, path) = place();
    let store = at(&path, START);
    for memory in list(&set, "memories") {
        let new = New {
            text: memory["text"].as_str().unwrap(),
            topics: Some(&words(&memory["topics"])),
            separate: true,
            ..New::default()
        };
        assert!(matches!(store.save(new), Ok(Saved::New(_))));
    }
    let requests = list(&set, "requests");
    let mut given = 0;
    for (kind, least) in [("worded", 0.95), ("reworded", 0.75), ("other", 0.85)] {
        let (mut right, mut all) = (0, 0);
        for request in requests.iter().filter(|request| request["kind"] == kind) {
            let found = store
                .recall(request["ask"].as_str().unwrap(), true)
                .unwrap();
            let want = list(request, "want");
            let wanted = |memory: &Memory| want.contains(&json!(memory.id));
            right += usize::from(if want.is_empty() {
                found.is_empty()
            } else {
                found.iter().any(wanted)
            });
            all += 1;
            given += found.len();
        }
        assert!(all >= 12, "{kind}");
        assert!(
            right as f64 / all as f64 >= least,
            "{kind}: {right} of {all}"
        );
    }
    let lines = given as f64 / requests.len() as f64;
    assert!(lines <= 1.4, "{lines}");
}

#[test]
fn many_writers_at_once_all_keep_their_memories() {
    let (_folder, path) = place();
    save(&at(&path, START), BIKE);
    let (writers, each) = (6, 5);
    let start = std::sync::Barrier::new(writers);
    std::thread::scope(|scope| {
        for writer in 0..writers {
            let (path, start) = (&path, &start);
            scope.spawn(move || {
                start.wait();
                for number in 0..each {
                    let text = format!("Shelf {writer} holds box {number} of screws.");
                    let new = New {
                        text: &text,
                        separate: true,
                        ..New::default()
                    };
                    // However busy the computer is: a refusal kept nothing, so it is asked again.
                    while let Err(why) = Store::new(path).save(new) {
                        assert!(why.to_string().contains("locked"), "{why}");
                    }
                }
            });
        }
    });
    let kept = Store::new(&path).newest(100, 0).unwrap();
    assert_eq!(kept.len(), writers * each + 1);
    let ids: HashSet<_> = kept.iter().map(|memory| memory.id).collect();
    let all: HashSet<_> = kept.iter().map(|memory| &memory.text).collect();
    assert_eq!((ids.len(), all.len()), (kept.len(), kept.len()));
}

#[test]
fn a_file_that_stays_busy_is_told_and_not_changed() {
    let (_folder, path) = place();
    let store = at(&path, START);
    save(&store, BIKE);
    let other = Connection::open(&path).unwrap();
    other.execute_batch("BEGIN IMMEDIATE").unwrap();
    let new = New {
        text: "The owner's car is blue.",
        ..New::default()
    };
    assert!(matches!(store.save(new), Err(Error::File(_))));
    other.execute_batch("ROLLBACK").unwrap();
    assert_eq!(texts(&store.newest(8, 0).unwrap()), [BIKE]);
}

/// A write-ahead log would keep the old words of a changed page beside the file.
#[test]
fn another_journal_mode_is_put_back_or_the_file_is_not_used() {
    let (_folder, path) = place();
    let store = at(&path, START);
    save(&store, BIKE);
    let mode = |db: &Connection, ask: &str| -> String {
        db.query_row(&format!("PRAGMA journal_mode{ask}"), [], |row| row.get(0))
            .unwrap()
    };
    let other = Connection::open(&path).unwrap();
    assert_eq!(mode(&other, " = WAL"), "wal");
    count(&other).unwrap(); // it has the log open
    let new = New {
        text: "The owner's car is blue.",
        ..New::default()
    };
    assert!(matches!(store.save(new), Err(Error::File(_))));
    drop(other);

    store.save(new).unwrap();
    assert_eq!(mode(&Connection::open(&path).unwrap(), ""), "delete");
    let files = fs::read_dir(path.parent().unwrap()).unwrap().flatten();
    let files: Vec<_> = files.map(|file| file.file_name()).collect();
    assert_eq!(files, ["memory.sqlite"]);
    assert_eq!(store.count().unwrap(), 2);
}

#[cfg(unix)]
#[test]
fn the_file_and_its_folder_are_private_and_the_folder_is_made_so_again() {
    use std::os::unix::fs::PermissionsExt;
    let (_folder, path) = place();
    let store = at(&path, START);
    save(&store, BIKE);
    let folder = path.parent().unwrap();
    let mode = |path: &Path| path.metadata().unwrap().permissions().mode() & 0o777;
    assert_eq!((mode(folder), mode(&path)), (0o700, 0o600));
    fs::set_permissions(folder, fs::Permissions::from_mode(0o755)).unwrap();
    assert_eq!(texts(&Store::new(&path).newest(8, 0).unwrap()), [BIKE]);
    assert_eq!(mode(folder), 0o700);
}
