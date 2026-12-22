//! `jarvis-ctl` as Python starts it.

use std::{
    io::Write as _,
    path::Path,
    process::{Command, Output, Stdio},
};

use serde_json::Value;

fn run(home: &Path, args: &[&str], input: &str) -> Output {
    let mut child = Command::new(env!("CARGO_BIN_EXE_jarvis-ctl"))
        .args(args)
        .env_clear()
        .env("HOME", home)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    // One that reads nothing may have ended before this.
    let _ = child.stdin.take().unwrap().write_all(input.as_bytes());
    child.wait_with_output().unwrap()
}

fn checked(home: &Path, file: &str) -> Value {
    let done = run(home, &["settings", "check"], file);
    assert!(done.status.success() && done.stderr.is_empty());
    serde_json::from_slice(&done.stdout).unwrap()
}

#[test]
fn a_file_gives_every_setting() {
    let home = tempfile::tempdir().unwrap();
    let read = checked(
        home.path(),
        "schema_version = 3\n[audio]\nheard_cue = false\n",
    );
    assert_eq!(read["values"]["audio"]["acknowledge"], "off");
    let data = home.path().join(".local/share/jarvis-host");
    assert_eq!(read["values"]["data_dir"], data.to_str().unwrap());
    assert_eq!(read["found"], 3);
    assert_eq!(read["notes"].as_array().unwrap().len(), 1);
}

#[test]
fn a_file_that_is_refused_says_which_keys_without_names_of_the_users_own() {
    let home = tempfile::tempdir().unwrap();
    let file = "[audio.rvc.voices.mine]\npitch = 99\n[files]\ndeny = [\"~\"]\n[mine]\n";
    let read = checked(home.path(), file);
    let keys = [
        "audio.rvc.voices.*.model",
        "audio.rvc.voices.*.pitch",
        "files.deny.*",
        "*",
    ];
    assert_eq!(read["keys"], serde_json::json!(keys));
    assert!(
        read["refused"]
            .as_str()
            .unwrap()
            .contains("audio.rvc.voices.mine.pitch")
    );
}

#[test]
fn broken_toml_is_refused_without_showing_the_line() {
    let home = tempfile::tempdir().unwrap();
    let read = checked(home.path(), "a = 1\n[owner]\nname = \"private words\n");
    let said = read["refused"].as_str().unwrap();
    assert!(
        said.contains("line 3") && !said.contains("private"),
        "{said}"
    );
    assert_eq!(read["keys"], serde_json::json!([]));
}

#[test]
fn it_says_its_version_and_takes_nothing_else() {
    let home = tempfile::tempdir().unwrap();
    let said = run(home.path(), &["--version"], "");
    assert!(
        said.stdout
            .starts_with(b"jarvis-ctl 0.1.0 protocol 1 sources ")
    );
    for args in [&[][..], &["status"], &["settings"]] {
        assert_eq!(run(home.path(), args, "").status.code(), Some(2));
    }
}
