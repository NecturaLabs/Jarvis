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
    assert!(set.starts_with(before));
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
