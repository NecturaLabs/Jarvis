//! What a comparison with Python cannot show (`tests/test_log_program.py`): other days, and a disk that
//! fails.

use std::{
    fs,
    os::unix::fs::{PermissionsExt as _, symlink},
    process::Command,
};

use jiff::{ToSpan as _, civil::Date};
use tempfile::TempDir;

use super::*;
use crate::files::{plain_name, prune, shrink};

type Done = Result<(), Box<dyn std::error::Error>>;

const RULES: Rules = Rules {
    level: 20,
    file_bytes: 1000,
    keep_days: 3,
    total_bytes: 0,
};
const ROOM: Rules = Rules {
    total_bytes: 1 << 30,
    ..RULES
};
const NOON: &str = "2026-07-02T12:00:00Z";

fn line(at: &str, level: &str, account: &str) -> Line {
    let labels = Labels {
        account: account.into(),
        request: "0123abcd".into(),
        ..Labels::default()
    };
    let said = json!({"ts": at, "level": level, "msg": "It ended", "event": "a.b"});
    let now = at.parse().expect("a time");
    Line::read(&said.to_string(), &labels, "web", now).expect("a line")
}

/// Each file under `root` with its lines, in order.
fn written(root: &Path) -> Vec<(String, Vec<Value>)> {
    let mut days: Vec<_> = fs::read_dir(root).into_iter().flatten().flatten().collect();
    days.sort_by_key(|day| day.path());
    let mut found = Vec::new();
    for day in days {
        let mut files: Vec<_> = fs::read_dir(day.path()).unwrap().flatten().collect();
        files.sort_by_key(|file| file.path());
        for file in files {
            let text = fs::read_to_string(file.path()).unwrap();
            let lines = text.lines().map(|line| serde_json::from_str(line).unwrap());
            found.push((day.file_name().into_string().unwrap(), lines.collect()));
        }
    }
    found
}

fn count(root: &Path) -> usize {
    written(root).iter().map(|(_, lines)| lines.len()).sum()
}

#[test]
fn names_and_days_are_the_contracts() {
    assert_eq!(FILES.at("day").words(), "[0-9]{4}-[0-9]{2}-[0-9]{2}");
    assert_eq!(FILES.at("not_in_a_name").words(), "[^A-Za-z0-9_-]+");
    for (name, plain) in [
        ("web", "web"),
        ("a b/../c", "a-b-c"),
        ("-é_é-", "_"),
        ("a--b", "a--b"),
        ("a-/-b", "a---b"),
        ("//", "jarvis"),
        ("", "jarvis"),
    ] {
        assert_eq!(plain_name(name), plain, "{name}");
    }
    assert!(is_day("2026-07-01") && is_day("9999-99-99"));
    for name in ["2026-7-01", "2026-07-011", "2026_07-01", "٢٠٢٦-07-01", ""] {
        assert!(!is_day(name), "{name}");
    }
}

#[test]
fn a_childs_line_keeps_its_name_and_no_secret() {
    let secret = format!("Bearer {}", "a1B2".repeat(10));
    let said = json!({
        "level": "ERROR", "msg": format!("It broke off: {secret}\u{1b}[2J"), "event": "a.b",
        "process": "jarvis-reader", "pid": 7, "request": "0123abcd", "why": "two words",
    });
    for (said, process, event) in [
        (said.to_string(), "jarvis-reader", "a.b"),
        (format!("no line: {secret}"), "", "program.output"),
        (
            r#"{"process": "jarvis-engine", "msg": "x"}"#.to_owned(),
            "",
            "",
        ),
    ] {
        let line = of_child(&said);
        assert!(
            !line.contains("a1B2a1B2") && !line.contains(['\n', '\u{1b}']),
            "{line}"
        );
        let whole = Line::read(&line, &Labels::default(), "web", Timestamp::now()).unwrap();
        let read: Value = serde_json::from_str(&whole.text()).unwrap();
        let name = if process.is_empty() { "web" } else { process };
        assert_eq!(read["process"], name, "{read}");
        assert_eq!(read["event"].as_str().unwrap_or_default(), event);
        if process == "jarvis-reader" {
            assert_eq!(
                (&read["pid"], &read["request"]),
                (&json!(7), &json!("0123abcd"))
            );
            assert_eq!(read["why"], "not-a-code");
        }
    }
}

#[test]
fn the_patterns_are_the_contracts() -> Done {
    let whole = concat!(env!("CARGO_MANIFEST_DIR"), "/../../contracts/logs.json");
    let contract: Value = serde_json::from_slice(&fs::read(whole)?)?;
    let patterns = json!({
        "event": r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){1,4}",
        "request": "[0-9a-f]{8,32}",
        "field": "[a-z][a-z0-9_]{0,31}",
        "code": "[A-Za-z0-9_.:/+*-]{1,96}",
    });
    assert_eq!(contract["patterns"], patterns);
    for level in contract["levels"].as_array().ok_or("levels")? {
        assert!(severity(level.as_str().ok_or("a level")?) > 0);
    }
    Ok(())
}

#[test]
fn the_defaults_and_the_environments_level() {
    let usual = Rules::of(None, "");
    assert_eq!((usual.level, usual.file_bytes), (20, 10 * MIB));
    assert_eq!((usual.keep_days, usual.total_bytes), (7, 500 * MIB));
    for (named, level) in [("DEBUG", 10), ("FATAL", 50), ("NOTSET", 20), ("LOUD", 20)] {
        assert_eq!(Rules::of(None, named).level, level, "{named}");
    }
}

#[test]
fn what_a_line_says_of_its_request_goes_before_the_labels() -> Done {
    let labels = Labels {
        request: "0123abcd".into(),
        account: "local".into(),
        session: "no code".into(),
        ..Labels::default()
    };
    let said = json!({"msg": "", "request": "89abcdef", "channel": "web"}).to_string();
    let line = Line::read(&said, &labels, "web", Timestamp::now()).ok_or("a line")?;
    assert_eq!(line.whose.as_deref(), Some("local"));
    let line: Value = serde_json::from_str(&line.text())?;
    assert_eq!(
        (&line["request"], &line["channel"]),
        (&json!("89abcdef"), &json!("web"))
    );
    assert_eq!(
        (&line["account"], line.get("session")),
        (&json!("local"), None)
    );
    Ok(())
}

#[test]
fn a_new_day_has_a_new_file_and_the_day_only_goes_forward() -> Done {
    let home = TempDir::new()?;
    let mut files = Files::new(home.path().into(), "web", ROOM);
    let next = "2026-07-03T12:00:00Z";
    for at in [NOON, next, NOON, next] {
        files.put(line(at, "INFO", "one"));
    }
    let found = written(home.path());
    assert_eq!(found.len(), 2);
    assert_eq!((found[0].1.len(), found[1].1.len()), (1, 3));
    assert_eq!(found[1].0, "2026-07-03");
    Ok(())
}

#[test]
fn an_account_has_a_share_of_each_day() -> Done {
    let home = TempDir::new()?;
    let size = line(NOON, "INFO", "one").text().len() as u64;
    let rules = Rules {
        total_bytes: SHARES * size * 3,
        file_bytes: 1 << 20,
        ..RULES
    };
    const SHARES: u64 = FILES.at("account_share").whole() as u64;
    let mut files = Files::new(home.path().into(), "web", rules);
    let mut left = |at: &str, level: &str, account: &str, times: usize| {
        let before = count(home.path());
        (0..times).for_each(|_| files.put(line(at, level, account)));
        count(home.path()) - before
    };
    assert_eq!(
        left(NOON, "INFO", "one", 9),
        3 + 1,
        "and a line that says so"
    );
    assert_eq!(left(NOON, "ERROR", "one", 9), 2, "up to as much again");
    assert_eq!(left(NOON, "INFO", "two", 2), 2, "nobody else is held back");
    assert_eq!(left("2026-07-01T12:00:00Z", "INFO", "one", 2), 0);
    assert_eq!(left("2026-07-03T12:00:00Z", "INFO", "one", 2), 2);
    Ok(())
}

#[test]
fn a_file_deleted_while_it_is_open_is_followed_by_another() -> Done {
    let home = TempDir::new()?;
    let logs = home.path().join("logs");
    let mut files = Files::new(logs.clone(), "web", ROOM);
    files.put(line(NOON, "INFO", "one"));
    fs::remove_dir_all(&logs)?;
    files.put(line(NOON, "INFO", "one"));
    files.put(line(NOON, "INFO", "one"));
    assert_eq!(count(&logs), 2);
    Ok(())
}

#[test]
fn what_a_disk_does_not_take_is_counted_and_told() -> Done {
    let home = TempDir::new()?;
    let logs = home.path().join("logs");
    fs::write(&logs, "no folder")?;
    let mut files = Files::new(logs.clone(), "web", ROOM);
    files.lost(2);
    for _ in 0..3 {
        files.put(line(NOON, "INFO", "one"));
    }
    fs::remove_file(&logs)?;
    files.put(line(NOON, "INFO", "one"));
    files.put(line(NOON, "INFO", "one"));
    let found = written(&logs);
    assert_eq!(found[0].1[0]["dropped"], 5);
    assert_eq!(found[0].1[1].get("dropped"), None);

    // A folder that nobody may write in, and a program that dropped some itself.
    fs::remove_dir_all(&logs)?;
    fs::set_permissions(home.path(), fs::Permissions::from_mode(0o500))?;
    let mut said = line(NOON, "INFO", "one");
    said.say_dropped(4);
    files.put(said);
    fs::set_permissions(home.path(), fs::Permissions::from_mode(0o700))?;
    files.put(line(NOON, "INFO", "one"));
    assert_eq!(written(&logs)[0].1[0]["dropped"], 5);
    Ok(())
}

const DISK: &str = "JARVIS_TEST_DISK";

/// This program runs again in a namespace of its own, where it may mount a small disk.
#[test]
fn a_full_disk_stops_nothing_and_leaves_whole_lines() -> Done {
    if let Some(disk) = env::var_os(DISK) {
        return fills(Path::new(&disk));
    }
    let own = ["-rm", "sh", "-c"];
    let usable = Command::new("unshare").args(own).arg("true").output();
    if !usable.is_ok_and(|done| done.status.success()) {
        eprintln!("not checked: no namespaces here");
        return Ok(());
    }
    let disk = TempDir::new()?;
    let script = "mount -t tmpfs -o size=64k none \"$JARVIS_TEST_DISK\" && exec \"$0\" \"$@\"";
    let done = Command::new("unshare")
        .args(own)
        .arg(script)
        .arg(env::current_exe()?)
        .args([
            "--exact",
            "tests::a_full_disk_stops_nothing_and_leaves_whole_lines",
        ])
        .arg("--nocapture")
        .env(DISK, disk.path())
        .output()?;
    let said = String::from_utf8_lossy(&done.stderr);
    assert!(done.status.success(), "{said}");
    assert_eq!(said.matches("could not write the log files in").count(), 1);
    Ok(())
}

fn fills(disk: &Path) -> Done {
    let (logs, other) = (disk.join("logs"), disk.join("other"));
    fs::write(&other, [0; 20_000])?;
    let rules = Rules {
        file_bytes: 1 << 20,
        ..ROOM
    };
    let mut files = Files::new(logs.clone(), "web", rules);
    (0..1000).for_each(|_| files.put(line(NOON, "INFO", "one")));
    let found = written(&logs);
    let kept = found[0].1.len();
    assert_eq!(found.len(), 1, "no new file for each line");
    assert!((100..900).contains(&kept), "{kept}");

    fs::remove_file(&other)?;
    files.put(line(NOON, "INFO", "one"));
    let found = written(&logs);
    assert_eq!((found.len(), found[0].1.len()), (1, kept + 1));
    assert_eq!(found[0].1[kept]["dropped"], 1000 - kept);
    Ok(())
}

#[test]
fn old_days_go_and_links_and_other_folders_stay() -> Done {
    let home = TempDir::new()?;
    let (root, other) = (home.path().join("logs"), home.path().join("mine"));
    for name in [
        "2026-06-28",
        "2026-06-29",
        "2026-06-30",
        "2026-07-02",
        "2026-13-45",
        "notes",
    ] {
        fs::create_dir_all(root.join(name))?;
        fs::write(root.join(name).join("a.jsonl"), "x")?;
    }
    fs::create_dir(&other)?;
    fs::write(other.join("a.jsonl"), "x")?;
    symlink(&other, root.join("2026-01-01"))?;

    let today = "2026-07-02".parse::<Date>()?;
    prune(&root, 3, today);
    let mut left: Vec<_> = fs::read_dir(&root)?
        .flatten()
        .filter_map(|day| day.file_name().into_string().ok())
        .collect();
    left.sort();
    assert_eq!(
        left,
        [
            "2026-01-01",
            "2026-06-30",
            "2026-07-02",
            "2026-13-45",
            "notes"
        ]
    );
    assert_eq!(shrink(&root, 1, today), 2, "what is no day yet comes last");
    assert!(!root.join("2026-06-30").exists());
    assert!(root.join("2026-07-02/a.jsonl").exists() && other.join("a.jsonl").exists());
    Ok(())
}

#[test]
fn a_time_that_cannot_be_is_now() -> Done {
    let now: Timestamp = NOON.parse()?;
    let at = |ts: &str| {
        let said = json!({"ts": ts, "msg": ""}).to_string();
        let line = Line::read(&said, &Labels::default(), "web", now);
        line.map(|line| line.at.timestamp())
    };
    let before = now.checked_sub(59.minutes())?;
    assert_eq!(at(&before.to_string()), Some(before));
    for odd in ["2026-07-02T12:00:01Z", "2026-07-02T11:00:00Z", "noon", ""] {
        assert_eq!(at(odd), Some(now), "{odd}");
    }
    Ok(())
}

#[test]
fn a_full_model_log_moves_once_and_never_through_a_link() -> Done {
    let home = TempDir::new()?;
    let (log, logs) = (home.path().join("strata.log"), home.path().join("logs"));
    fs::write(&log, "one\ntwo\n")?;
    let held = fs::File::open(&log)?;
    held.lock()?;
    assert_eq!(model_log::moved(&log, &logs, 4)?, 0);
    held.unlock()?;
    assert_eq!(model_log::moved(&log, &logs, 8)?, 0);
    assert!(!logs.exists());

    assert_eq!(model_log::moved(&log, &logs, 4)?, 8);
    assert_eq!(fs::read(&log)?, b"");
    let day = fs::read_dir(&logs)?.next().ok_or("a day")??.path();
    let kept = fs::read_dir(day)?.next().ok_or("a file")??;
    assert_eq!(fs::read(kept.path())?, b"two\n");
    assert_eq!(kept.metadata()?.permissions().mode() & 0o777, 0o600);
    assert!(kept.file_name().to_string_lossy().ends_with("-strata.log"));

    let link = home.path().join("link");
    symlink(&log, &link)?;
    fs::write(&log, "one\ntwo\n")?;
    let refused = model_log::moved(&link, &logs, 4).map_err(|error| error.raw_os_error());
    assert_eq!(refused, Err(Some(rustix::io::Errno::LOOP.raw_os_error())));
    assert_eq!(fs::read(&log)?.len(), 8);
    Ok(())
}
