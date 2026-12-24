use super::*;

const DIGEST: Rules = Rules {
    keep_days: 0,
    digest: true,
};

fn read(dir: &Path, name: &str) -> String {
    std::fs::read_to_string(dir.join(name)).unwrap_or_default()
}

/// `tests/test_audit_cases.py` holds `jarvis/audit.py` to the same file.
#[test]
fn events_are_written_and_expire_as_the_shared_cases_say() {
    let cases: Value =
        serde_json::from_str(include_str!("../../../../contracts/cases/audit.json")).unwrap();
    let now: Timestamp = cases["now"].as_str().unwrap().parse().unwrap();
    for case in cases["events"].as_array().unwrap() {
        assert_eq!(Value::from(entry(&case["event"], now, false)), case["full"]);
        assert_eq!(
            Value::from(entry(&case["event"], now, true)),
            case["digest"]
        );
    }
    for case in cases["times"].as_array().unwrap() {
        let line = case["line"].as_str().unwrap();
        let when = case["when"].as_str().map(|when| when.parse().unwrap());
        assert_eq!(written_at(line.as_bytes()), when, "{line}");
    }
    for case in cases["logs"].as_array().unwrap() {
        let state = tempfile::tempdir().unwrap();
        for (name, lines) in case["before"].as_object().unwrap() {
            std::fs::write(state.path().join(name), lines.as_str().unwrap()).unwrap();
        }
        let log = AuditLog {
            state: state.path(),
            rules: Rules {
                keep_days: case["keep_days"].as_u64().unwrap() as u32,
                digest: false,
            },
        };
        match case["add"].as_object() {
            None => log.expire_at(now).unwrap(),
            Some(event) => {
                let most = case["log_bytes"].as_u64().unwrap();
                drop(log.write(&event.clone().into(), now, most).unwrap());
            }
        }
        // Two programs write the same event with their own spaces and order.
        let events = |lines: &str| -> Vec<Value> {
            let read = |line| serde_json::from_str(line).unwrap_or(Value::from(line));
            lines.lines().map(read).collect()
        };
        for name in files() {
            let after = case["after"][&name].as_str();
            assert_eq!(state.path().join(&name).exists(), after.is_some(), "{case}");
            let now = events(&read(state.path(), &name));
            assert_eq!(now, events(after.unwrap_or_default()), "{case}");
        }
    }
}

#[test]
fn the_newest_event_is_found_as_the_shared_cases_say() {
    let cases: Value =
        serde_json::from_str(include_str!("../../../../contracts/cases/audit.json")).unwrap();
    for case in cases["last"].as_array().unwrap() {
        let state = tempfile::tempdir().unwrap();
        for (name, lines) in case["before"].as_object().unwrap() {
            std::fs::write(state.path().join(name), lines.as_str().unwrap()).unwrap();
        }
        let log = AuditLog {
            state: state.path(),
            rules: Rules::default(),
        };
        let found = log.last(case["wanted"].as_object().unwrap());
        assert_eq!(found.unwrap_or_default(), case["found"], "{case}");
    }
}

#[test]
fn a_line_begins_with_its_time() {
    let state = tempfile::tempdir().unwrap();
    let log = AuditLog {
        state: state.path(),
        rules: Rules::default(),
    };
    log.record(&json!({"event": "e", "a": null, "z": "}"}))
        .unwrap();
    log.record(&json!({})).unwrap();
    let written = read(state.path(), NAME);
    assert_eq!(written.lines().count(), 2);
    for line in written.lines() {
        assert!(line.starts_with("{\"ts\":\"2"), "{line}");
        assert!(serde_json::from_str::<Value>(line).is_ok(), "{line}");
    }
    let last = log
        .last(json!({"event": "e"}).as_object().unwrap())
        .unwrap();
    assert_eq!((&last["a"], &last["z"]), (&Value::Null, &json!("}")));
}

#[test]
fn writers_at_once_lose_no_event_while_the_log_is_moved_aside() {
    let state = tempfile::tempdir().unwrap();
    let log = AuditLog {
        state: state.path(),
        rules: DIGEST,
    };
    std::thread::scope(|scope| {
        for writer in 0..4 {
            let log = &log;
            scope.spawn(move || {
                for number in 0..25 {
                    let event = json!({"event": "fixture", "id": writer * 25 + number});
                    drop(log.write(&event, Timestamp::now(), 2000).unwrap());
                }
            });
        }
    });
    let all: String = files().map(|name| read(state.path(), &name)).collect();
    let mut ids: Vec<_> = all
        .lines()
        .map(|line| serde_json::from_str::<Value>(line).unwrap()["id"].as_u64())
        .collect();
    ids.sort_unstable();
    assert_eq!(ids, (0..100).map(Some).collect::<Vec<_>>());
}

#[cfg(unix)]
#[test]
fn the_log_is_private_and_never_a_link() {
    use std::os::unix::fs::{PermissionsExt, symlink};
    let state = tempfile::tempdir().unwrap();
    let log = AuditLog {
        state: state.path(),
        rules: Rules::default(),
    };
    let path = state.path().join(NAME);
    std::fs::write(&path, "").unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o644)).unwrap();
    log.record(&json!({"event": "fixture"})).unwrap();
    let mode = std::fs::metadata(&path).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
    std::fs::remove_file(&path).unwrap();
    let other = state.path().join("other");
    std::fs::write(&other, "").unwrap();
    symlink(&other, &path).unwrap();
    assert!(log.record(&json!({"event": "fixture"})).is_err());
    assert!(log.ready().is_err());
    assert_eq!(std::fs::read_to_string(other).unwrap(), "");
}

#[test]
fn the_lock_ends_before_an_inherited_descriptor_closes() {
    let state = tempfile::tempdir().unwrap();
    let dir = Dir::open(state.path(), false).unwrap();
    let log = open(&dir, Instant::now()).unwrap();
    // A program started meanwhile can keep the open file until it runs.
    let inherited = log.0.try_clone().unwrap();
    drop(log);
    drop(open(&dir, Instant::now()).unwrap());
    drop(inherited);
}

const OLD: &str = "{\"at\":1700000000,\"event\":\"old\"}\n";

fn month(state: &Path) -> AuditLog<'_> {
    let rules = Rules {
        keep_days: 30,
        digest: false,
    };
    AuditLog { state, rules }
}

fn held(dir: &Dir) -> Lease {
    Lease(dir.lock_file(NAME).unwrap())
}

/// Others write, and move the log aside, while one still waits for a slow disk.
#[test]
fn a_slow_disk_keeps_no_other_writer_waiting() {
    let state = tempfile::tempdir().unwrap();
    let log = month(state.path());
    let mine = log.write(&json!({"event": "mine"}), Timestamp::now(), LOG_BYTES);
    settled(mine.unwrap(), |file| {
        log.record(&json!({"event": "theirs"}))?;
        rotate(&Dir::open(state.path(), false)?)?;
        log.record(&json!({"event": "later"}))?;
        file.sync_data()
    })
    .unwrap();
    let before = read(state.path(), &older(1));
    assert!(before.find("mine").unwrap() < before.find("theirs").unwrap());
    assert!(read(state.path(), NAME).contains("later"));
}

/// A client that waits for the lock while another one starts, moves the log aside and expires it.
#[test]
fn a_waiting_writer_goes_on_when_the_log_it_waited_for_is_gone() {
    for (rest, older) in [("", 0), ("damaged\n", 1)] {
        let state = tempfile::tempdir().unwrap();
        std::fs::write(state.path().join(NAME), format!("{OLD}{rest}")).unwrap();
        let log = month(state.path());
        let dir = Dir::open(state.path(), false).unwrap();
        let lock = held(&dir);
        std::thread::scope(|scope| {
            let writer = scope.spawn(|| log.record_action(&json!({"event": "mine"})));
            std::thread::sleep(Duration::from_millis(100));
            rotate(&dir).unwrap();
            drop(lock);
            log.expire_older(&dir, Timestamp::now());
            writer.join().unwrap().unwrap();
        });
        // Windows lets nobody read the old log while the writer has its lock, and such a log is left
        // for the next time.
        log.expire_older(&dir, Timestamp::now());
        assert!(read(state.path(), NAME).contains("mine"));
        let left = files()
            .skip(1)
            .filter(|name| state.path().join(name).exists());
        assert_eq!(left.count(), older);
    }
}

#[test]
fn a_running_client_loses_nothing_while_others_start() {
    for _ in 0..40 {
        let state = tempfile::tempdir().unwrap();
        std::fs::write(state.path().join(NAME), OLD.repeat(2000)).unwrap();
        let log = month(state.path());
        std::thread::scope(|scope| {
            for client in 0..4 {
                let log = &log;
                scope.spawn(move || {
                    log.expire().unwrap();
                    for number in 0..5 {
                        let event = json!({"event": "mine", "id": client * 5 + number});
                        log.record_action(&event).unwrap();
                    }
                });
            }
        });
        let all: String = files().map(|name| read(state.path(), &name)).collect();
        assert_eq!(all.matches("mine").count(), 20);
        assert_eq!(all.matches("old").count(), 0);
    }
}

#[cfg(unix)]
#[test]
fn a_full_log_that_cannot_be_moved_is_written_on() {
    use std::os::unix::fs::PermissionsExt;
    let mode = |path: &Path, mode| {
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).unwrap();
    };
    let state = tempfile::tempdir().unwrap();
    let full = "x".repeat(LOG_BYTES as usize - 1) + "\n";
    std::fs::write(state.path().join(NAME), &full).unwrap();
    for number in 1..=OLDER_LOGS {
        std::fs::write(state.path().join(older(number)), number.to_string()).unwrap();
    }
    mode(state.path(), 0o500);
    let log = month(state.path());
    let written = log
        .ready()
        .and_then(|()| log.record_action(&json!({"event": "mine"})));
    mode(state.path(), 0o700);
    written.unwrap();
    assert!(read(state.path(), NAME)[full.len()..].contains("mine"));
    for number in 1..=OLDER_LOGS {
        assert_eq!(read(state.path(), &older(number)), number.to_string());
    }
}

#[test]
fn a_log_of_any_size_loses_its_old_events() {
    let state = tempfile::tempdir().unwrap();
    // One line that no program can read, longer than what was once read of a log.
    let damaged = "x".repeat(81 << 20) + "\n";
    std::fs::write(state.path().join(NAME), format!("{OLD}{damaged}{OLD}")).unwrap();
    month(state.path()).expire().unwrap();
    assert!(read(state.path(), &older(1)) == damaged);
}

#[test]
fn no_older_log_goes_when_the_log_itself_cannot_be_moved() {
    let state = tempfile::tempdir().unwrap();
    let dir = Dir::open(state.path(), false).unwrap();
    let path = |name: &str| state.path().join(name);
    // The third is not there.
    for number in (1..=OLDER_LOGS).filter(|&number| number != 3) {
        std::fs::write(path(&older(number)), number.to_string()).unwrap();
    }
    let before: Vec<_> = files().map(|name| read(state.path(), &name)).collect();
    for _ in 0..3 {
        rotate_by(&|from, to| {
            if from == NAME {
                Err(io::ErrorKind::PermissionDenied.into())
            } else {
                dir.rename(from, to)
            }
        })
        .unwrap_err();
        let after: Vec<_> = files().map(|name| read(state.path(), &name)).collect();
        assert_eq!(after, before);
    }
}

#[test]
fn an_event_waits_for_the_lock_no_longer_than_it_may() {
    let state = tempfile::tempdir().unwrap();
    let dir = Dir::open(state.path(), true).unwrap();
    let _lock = held(&dir);
    let start = Instant::now();
    let error = month(state.path()).record(&json!({"event": "mine"}));
    assert_eq!(error.unwrap_err().kind(), io::ErrorKind::WouldBlock);
    assert!(start.elapsed() >= WAIT && start.elapsed() < WAIT + Duration::from_millis(400));
}
