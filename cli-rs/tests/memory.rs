//! The native command edits the same private SQLite store as the Python client.
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Write},
    path::Path,
    process::{Command, Stdio},
};

fn memory(dir: &Path) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_jarvis-rs"));
    command
        .current_dir(dir)
        .env_clear()
        .env("HOME", dir)
        .env("XDG_STATE_HOME", dir)
        .env("XDG_CONFIG_HOME", dir)
        .env("XDG_CACHE_HOME", dir)
        .env("PIPEWIRE_REMOTE", "/nonexistent")
        .env("PULSE_SERVER", "unix:/nonexistent")
        .env("TZ", "UTC")
        .arg("memory");
    command
}

fn agent(dir: &Path, args: &[&str], code: i32) -> Value {
    let output = memory(dir).args(args).arg("--agent").output().unwrap();
    assert_eq!(output.status.code(), Some(code), "{output:?}");
    assert!(output.stderr.is_empty());
    let value: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(value["exit"], code);
    assert_eq!(value["ok"], code == 0);
    value
}

fn seed(dir: &Path) -> Connection {
    fs::create_dir(dir.join("jarvis")).unwrap();
    let path = dir.join("jarvis/memory.sqlite");
    let db = Connection::open(&path).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
    }
    db.execute_batch(include_str!("memory_schema.sql")).unwrap();
    db.execute_batch(
        "
        INSERT INTO memories VALUES
          (1,'The café opens early.','hours','the café opens early',0,0,1,'1970-01-04',1),
          (2,'The bikes are blue.','','the bikes are blue',86400,86400,0,'',1);
    ",
    )
    .unwrap();
    db
}

#[test]
fn missing_store_validates_before_lookup_and_stays_absent() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    for (args, error) in [
        (
            &["list", "word"][..],
            "FAIL list takes no words  -> jarvis memory search WORDS",
        ),
        (
            &["forget", "bad"],
            "FAIL forget takes the numbers of the memories  -> jarvis memory forget 12 15",
        ),
        (
            &["correct", "1"],
            "FAIL correct takes a memory's number and its new text  -> jarvis memory correct 12 \"...\"",
        ),
        (
            &["--topics", "abc"],
            "FAIL --topics goes with correct  -> jarvis memory correct 12 \"...\" --topics \"a, b\"",
        ),
    ] {
        assert_eq!(agent(dir, args, 2)["error"], error);
    }
    assert_eq!(
        agent(dir, &["forget", "3", "3", "4", "--yes"], 1)["error"],
        "FAIL there is no memory [3], [4]  -> jarvis memory"
    );
    assert_eq!(
        agent(dir, &["correct", "7", "new words"], 1)["error"],
        "FAIL there is no memory [7]  -> jarvis memory"
    );
    assert!(!dir.join("jarvis").exists());
}

#[test]
fn listing_search_and_unused_follow_the_existing_index() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    seed(dir);
    let listing = memory(dir).output().unwrap();
    assert_eq!(
        String::from_utf8(listing.stdout).unwrap(),
        "2 kept, newest first:\n[2] 1970-01-02  The bikes are blue.\n[1] 1970-01-01  The café opens early.  (topics: hours; saved beside outside text)\n"
    );
    let stale = agent(dir, &["--unused", "30"], 0);
    assert_eq!(stale["memories"][0]["id"], 2);
    assert_eq!(stale["memories"][1]["used"], "1970-01-04T00:00:00+00:00");
    for (query, id) in [("the cafe", 1), ("bike", 2), ("hours", 1)] {
        let result = agent(dir, &["search", query], 0);
        assert_eq!(result["memories"].as_array().unwrap().len(), 1);
        assert_eq!(result["memories"][0]["id"], id);
    }
}

#[test]
fn memory_uses_the_requested_calendar_day_but_keeps_wire_times_in_utc() {
    let tmp = tempfile::tempdir().unwrap();
    seed(tmp.path());
    for (zone, day) in [("Etc/GMT+8", "1969-12-31"), ("Etc/GMT-8", "1970-01-01")] {
        let output = memory(tmp.path()).env("TZ", zone).output().unwrap();
        assert!(output.status.success(), "{output:?}");
        let lines = String::from_utf8(output.stdout).unwrap();
        assert!(
            lines
                .lines()
                .any(|line| line.starts_with(&format!("[1] {day}  "))),
            "{lines}"
        );
        let output = memory(tmp.path())
            .env("TZ", zone)
            .arg("--agent")
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
        let value: Value = serde_json::from_slice(&output.stdout).unwrap();
        let first = &value["memories"][1];
        assert_eq!(first["id"], 1);
        assert_eq!(first["changed"], "1970-01-01T00:00:00+00:00");
        assert_eq!(first["used"], "1970-01-04T00:00:00+00:00");
    }
}

#[test]
fn edits_validate_before_mutation_and_audit_only_ids() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let db = seed(dir);
    assert_eq!(
        agent(dir, &["forget", "1", "7", "--yes"], 1)["error"],
        "FAIL there is no memory [7]  -> jarvis memory"
    );
    assert_eq!(
        agent(dir, &["forget", "1"], 2)["error"],
        "FAIL forget asks at the terminal, and nobody is there  -> add --yes to forget unasked"
    );
    assert_eq!(
        agent(dir, &["correct", "1", "The bikes are BLUE!"], 1)["error"],
        "FAIL memory [2] already says that; nothing was changed"
    );
    let code = "a1".repeat(17);
    for args in [
        vec!["correct", "1", &code],
        vec!["correct", "1", "New hours", "--topics", &code],
    ] {
        assert_eq!(
            agent(dir, &args, 1)["error"],
            "FAIL long-term memory never keeps a secret, and it holds a long key or code"
        );
    }
    assert_eq!(
        agent(dir, &["correct", "1", "..."], 2)["error"],
        "FAIL a memory needs some words"
    );
    assert_eq!(
        db.query_row("SELECT revision FROM memories WHERE id=1", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        1
    );
    assert!(!dir.join("jarvis/audit.jsonl").exists());
    let kept = agent(dir, &["correct", "1", "The café opens late."], 0);
    assert_eq!(kept["corrected"]["outside"], true);
    let edited = agent(
        dir,
        &[
            "correct",
            "1",
            "The café closes early.",
            "--topics",
            "shop,shop, tea",
        ],
        0,
    );
    assert_eq!(edited["corrected"]["outside"], false);
    assert_eq!(edited["corrected"]["topics"], json!(["shop", "tea"]));
    assert_eq!(agent(dir, &["search", "tea"], 0)["memories"][0]["id"], 1);
    assert_eq!(
        agent(dir, &["forget", "1", "2", "1", "--yes"], 0)["forgotten"],
        json!([1, 2])
    );
    assert_eq!(agent(dir, &[], 0)["count"], 0);
    let audit = fs::read_to_string(dir.join("jarvis/audit.jsonl")).unwrap();
    assert_eq!(audit.lines().count(), 3);
    assert!(!audit.contains("café"));
}

#[test]
fn changed_while_prompting_is_kept_even_with_the_same_revision() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let db = seed(dir);
    let mut child = memory(dir)
        .args(["forget", "1"])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut line = String::new();
    // Keep the pipe open until the prompt has flushed. Dropping it after
    // the first line could kill the child while it was printing the question.
    let mut stdout = BufReader::new(child.stdout.take().unwrap());
    stdout.read_line(&mut line).unwrap();
    assert!(line.starts_with("[1] "), "{line}");
    let mut prompt = Vec::new();
    stdout.read_until(b']', &mut prompt).unwrap();
    assert_eq!(prompt, b"Forget this memory for good? [y/N]");
    db.execute("UPDATE memories SET changed=0.25 WHERE id=1", [])
        .unwrap();
    child.stdin.take().unwrap().write_all(b"yes\n").unwrap();
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert_eq!(
        output.stderr,
        b"FAIL memory [1] changed meanwhile and was kept  -> look at it again\n"
    );
    assert_eq!(agent(dir, &[], 0)["count"], 2);
}

#[cfg(unix)]
#[test]
fn refuses_public_memory_file() {
    use std::os::unix::fs::PermissionsExt;
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    seed(dir);
    let path = dir.join("jarvis/memory.sqlite");
    fs::set_permissions(&path, fs::Permissions::from_mode(0o644)).unwrap();
    assert_eq!(
        agent(dir, &["forget", "1", "--yes"], 1)["error"],
        format!(
            "FAIL long-term memory could not be used: the memory file is not private (others can read it)  -> check {}",
            path.display()
        )
    );
}

#[cfg(unix)]
#[test]
fn a_store_behind_a_link_is_neither_shown_nor_changed() {
    let tmp = tempfile::tempdir().unwrap();
    let real = tmp.path().join("real");
    fs::create_dir(&real).unwrap();
    drop(seed(&real));
    let store = real.join("jarvis/memory.sqlite");
    let before = fs::read(&store).unwrap();
    let link = tmp.path().join("link");
    std::os::unix::fs::symlink(&real, &link).unwrap();
    for args in [
        &["list"][..],
        &["search", "bikes"],
        &["forget", "1", "--yes"],
        &["correct", "1", "New words."],
    ] {
        let mut command = memory(tmp.path());
        let said = command.env("XDG_STATE_HOME", &link).args(args).output();
        let said = said.unwrap();
        assert_eq!(said.status.code(), Some(1), "{said:?}");
        let told = String::from_utf8([said.stdout, said.stderr].concat()).unwrap();
        assert!(told.contains("its folder is a link"), "{told}");
        assert!(!told.contains("bikes"), "{told}");
    }
    assert_eq!(fs::read(&store).unwrap(), before);
    assert!(!real.join("jarvis/audit.jsonl").exists());
}

#[test]
fn automated_forget_shows_the_selection_without_reading_confirmation() {
    let tmp = tempfile::tempdir().unwrap();
    seed(tmp.path());
    let input = tmp.path().join("input");
    fs::write(&input, b"yes\n").unwrap();
    let output = memory(tmp.path())
        .args(["forget", "1", "--agent"])
        .env("JARVIS_AGENT_FORMAT", "1")
        .stdin(fs::File::open(input).unwrap())
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2));
    let value: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(
        value["output"],
        "[1] 1970-01-01  The café opens early.  (topics: hours; saved beside outside text)"
    );
    assert_eq!(agent(tmp.path(), &[], 0)["count"], 2);
}
