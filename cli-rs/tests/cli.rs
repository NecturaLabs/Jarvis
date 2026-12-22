//! Exercise the installed command boundary with an isolated profile.
use serde_json::{Value, json};
use std::{
    path::Path,
    process::{Command, Stdio},
};

fn run(dir: &Path, args: &[&str], code: i32) -> Value {
    let result = Command::new(env!("CARGO_BIN_EXE_jarvis-rs"))
        .args(args)
        .current_dir(dir)
        .env("XDG_CONFIG_HOME", dir.join("config"))
        .env("XDG_STATE_HOME", dir.join("state"))
        .env("XDG_CACHE_HOME", dir.join("cache"))
        .env("JARVIS_AGENT_FORMAT", "1")
        .env("PIPEWIRE_REMOTE", "/nonexistent")
        .env("PULSE_SERVER", "unix:/nonexistent")
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(result.status.code(), Some(code), "{args:?} {result:?}");
    assert!(result.stderr.is_empty(), "{result:?}");
    assert_eq!(
        result.stdout.iter().filter(|&&byte| byte == b'\n').count(),
        1
    );
    let answer: Value = serde_json::from_slice(&result.stdout).unwrap();
    assert_eq!(answer["exit"], code);
    assert_eq!(answer["ok"], code == 0);
    answer
}
#[test]
fn clean_inspection_is_read_only() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    assert_eq!(
        run(dir, &["server", "--agent"], 0),
        json!({"command":"server","exit":0,"ok":true,"server":null,"source":"none","configured":null,"default":null})
    );
    assert_eq!(
        run(dir, &["--version"], 0)["output"],
        concat!("jarvis ", env!("CARGO_PKG_VERSION"))
    );
    assert!(dir.read_dir().unwrap().next().is_none());
}
#[test]
fn interactive_and_invalid_inputs_are_one_refusal() {
    let tmp = tempfile::tempdir().unwrap();
    for args in [
        &[][..],
        &["login"],
        &["listen"],
        &["acp"],
        &["unknown"],
        &["--bogus"],
        &["-p"],
    ] {
        assert!(run(tmp.path(), args, 2)["error"].is_string());
    }
}
#[test]
fn changing_server_keeps_other_settings_and_failed_input_is_inert() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let path = dir.join("config/jarvis/config.toml");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    let before = "# preserved\n[chat]\ntime_format = \"24h\"\n";
    std::fs::write(&path, before).unwrap();
    assert_eq!(
        run(dir, &["--agent", "server", "https://EXAMPLE.ORG/"], 0)["server"],
        "https://example.org"
    );
    let set = std::fs::read_to_string(&path).unwrap();
    assert_eq!(
        set,
        "# preserved\nschema_version = 4\n\n[chat]\ntime_format = \"24h\"\n\n[client]\nserver_url = \"https://example.org\"\n"
    );
    for url in [
        "http://outside.example",
        "https://user@example.org",
        "https://example.org/?q=1",
    ] {
        run(dir, &["server", url], 2);
        assert_eq!(std::fs::read_to_string(&path).unwrap(), set);
    }
    assert_eq!(
        run(dir, &["server", "--reset"], 0)["configured"],
        Value::Null
    );
}
#[test]
fn archive_excludes_sign_in_and_private_editor_and_recovery_data() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let state = dir.join("state/jarvis");
    for name in [
        "sessions/editor/session.json",
        "sessions/recovery/receipt.json",
        "sessions/abc.json",
        "tui-history",
        "audit.jsonl",
        "audit.jsonl.2",
        "tester-auth.json",
        "memory.sqlite",
    ] {
        let file = state.join(name);
        std::fs::create_dir_all(file.parent().unwrap()).unwrap();
        std::fs::write(file, name).unwrap();
    }
    let result = run(dir, &["archive", "archive.zip"], 0);
    assert_eq!(
        result["files"],
        json!([
            "audit.jsonl",
            "audit.jsonl.2",
            "tui-history",
            "sessions/abc.json"
        ])
    );
    let zip = zip::ZipArchive::new(std::fs::File::open(dir.join("archive.zip")).unwrap()).unwrap();
    assert_eq!(zip.len(), 4);
    run(dir, &["archive", "archive.zip"], 1);
    run(dir, &["forget"], 2);
    assert!(state.join("sessions/editor").exists());
    run(dir, &["forget", "--everything"], 0);
    assert!(!state.join("sessions").exists());
    assert!(!state.join("audit.jsonl.2").exists());
    assert!(state.join("tester-auth.json").exists());
    assert!(state.join("memory.sqlite").exists());
}
#[test]
fn archive_and_forget_wait_for_a_client_that_writes_the_audit_log() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let state = dir.join("state/jarvis");
    std::fs::create_dir_all(&state).unwrap();
    for name in ["audit.jsonl", "audit.jsonl.1"] {
        std::fs::write(state.join(name), name).unwrap();
    }
    let log = std::fs::File::open(state.join("audit.jsonl")).unwrap();
    log.lock().unwrap();
    run(dir, &["archive", "archive.zip"], 1);
    run(dir, &["forget", "--everything"], 1);
    assert!(!dir.join("archive.zip").exists());
    assert!(state.join("audit.jsonl.1").exists());
    drop(log);
    run(dir, &["archive", "archive.zip"], 0);
    run(dir, &["forget", "--everything"], 0);
    assert!(!state.join("audit.jsonl").exists() && !state.join("audit.jsonl.1").exists());
}
#[test]
fn a_wrong_word_for_the_audit_log_s_text_is_said() {
    let tmp = tempfile::tempdir().unwrap();
    let config = tmp.path().join("config/jarvis");
    std::fs::create_dir_all(&config).unwrap();
    for (words, code) in [("full", 0), ("digest", 0), ("Digest", 1), ("", 1)] {
        let settings = format!("[privacy]\naudit_text = \"{words}\"\n");
        std::fs::write(config.join("config.toml"), settings).unwrap();
        let result = run(tmp.path(), &["server"], code);
        if code == 1 {
            let said = result.to_string();
            assert!(said.contains("privacy.audit_text"), "{said}");
            assert!(
                said.contains("Input should be 'full' or 'digest'"),
                "{said}"
            );
        }
    }
}
#[test]
fn read_only_filters_tools_and_denials_are_transitive() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let t = run(dir, &["--read-only", "tools"], 0);
    assert_eq!(t["command"], "tools");
    assert!(t["tools"].as_array().unwrap().contains(&json!("read_file")));
    assert!(
        !t["tools"]
            .as_array()
            .unwrap()
            .contains(&json!("run_command"))
    );
    std::fs::create_dir_all(dir.join("config/jarvis")).unwrap();
    std::fs::write(
        dir.join("config/jarvis/config.toml"),
        "[boundaries.classes]\nuse_tools='deny'\nread_file='deny'\n",
    )
    .unwrap();
    let t = run(dir, &["tools"], 0);
    let list = t["tools"].as_array().unwrap();
    for name in [
        "use_tools",
        "workspace_list",
        "spotify_play",
        "read_guide",
        "read_file",
        "create_document",
    ] {
        assert!(!list.contains(&json!(name)));
    }
}
#[test]
fn memory_preserves_account_and_outside_marker() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    let state = dir.join("state/jarvis");
    assert_eq!(run(dir, &["memory"], 0)["count"], 0);
    assert!(!state.join("memory.sqlite").exists());
    std::fs::create_dir_all(&state).unwrap();
    let db = rusqlite::Connection::open(state.join("memory.sqlite")).unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let path = state.join("memory.sqlite");
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o600)).unwrap();
        assert_eq!(path.metadata().unwrap().permissions().mode() & 0o777, 0o600);
    }
    db.execute_batch(include_str!("memory_schema.sql")).unwrap();
    db.execute_batch(
        "INSERT INTO memories VALUES(7,'red mug','kitchen','red mug',2.0,3.0,1,'',1);",
    )
    .unwrap();
    let item = run(dir, &["memory", "search", "mug"], 0);
    assert_eq!(item["memories"][0]["topics"], json!(["kitchen"]));
    let edited = run(dir, &["memory", "correct", "7", "green mug"], 0);
    assert_eq!(edited["corrected"]["outside"], true);
    run(dir, &["memory", "forget", "7"], 2);
    run(dir, &["memory", "forget", "7", "99", "--yes"], 1);
    assert_eq!(run(dir, &["memory"], 0)["count"], 1);
    assert_eq!(
        run(dir, &["memory", "forget", "7", "--yes"], 0)["forgotten"],
        json!([7])
    );
}

#[test]
fn subcommand_parsers_do_not_inherit_unknown_conflicts() {
    let tmp = tempfile::tempdir().unwrap();
    for cmd in [
        "acp",
        "archive",
        "doctor",
        "forget",
        "help",
        "login",
        "logout",
        "listen",
        "memory",
        "model",
        "server",
        "spotify",
        "status",
        "tools",
        "trust",
        "uninstall",
        "update",
        "usage",
        "wake",
    ] {
        let result = run(tmp.path(), &[cmd, "--help"], 0);
        assert!(result["output"].is_string(), "{cmd}");
    }
}

#[test]
fn standalone_updates_use_the_install_command() {
    let tmp = tempfile::tempdir().unwrap();
    let response = run(tmp.path(), &["update"], 0);
    assert_eq!(response["updated"], false);
    assert!(
        response["instruction"]
            .as_str()
            .unwrap()
            .contains("rerun the install command")
    );
}

#[test]
fn a_direct_reader_alone_does_not_leave_an_empty_loader() {
    let tmp = tempfile::tempdir().unwrap();
    let dir = tmp.path();
    std::fs::create_dir_all(dir.join("config/jarvis")).unwrap();
    let mut config = String::from("[boundaries.classes]\n");
    let catalog: serde_json::Value = serde_json::from_str(jarvis_contracts::CATALOG).unwrap();
    for tool in catalog["tools"].as_array().unwrap() {
        let name = tool["schema"]["function"]["name"].as_str().unwrap();
        if tool["group"] != "core" && name != "read_guide" {
            config.push_str(&format!("{name}='deny'\n"));
        }
    }
    std::fs::write(dir.join("config/jarvis/config.toml"), config).unwrap();
    let list = run(dir, &["tools"], 0);
    let names = list["tools"].as_array().unwrap();
    assert!(names.contains(&json!("read_guide")));
    assert!(!names.contains(&json!("use_tools")));
}
