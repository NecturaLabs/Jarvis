//! The launcher answers `--purge-state` itself: the client it starts may be an older build.
use std::{fs, process::Command};

#[test]
fn the_launcher_never_passes_a_purge_on() {
    let tmp = tempfile::tempdir().unwrap();
    let chat = tmp.path().join("state/jarvis/sessions/chat.json");
    fs::create_dir_all(chat.parent().unwrap()).unwrap();
    fs::write(&chat, b"the user's").unwrap();
    for args in [
        &["uninstall", "--yes", "--purge-state"][..],
        &["uninstall", "--purge-state"],
        &["--read-only", "uninstall", "--purge-state", "--yes"],
        &["--agent", "uninstall", "--yes", "--purge-state"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_jarvis-launcher"))
            .args(args)
            .env("HOME", tmp.path())
            .env("LOCALAPPDATA", tmp.path())
            .env("XDG_STATE_HOME", tmp.path().join("state"))
            .env_remove("JARVIS_AGENT_FORMAT")
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{args:?}");
        let said = [output.stdout, output.stderr].concat();
        let said = String::from_utf8(said).unwrap();
        assert!(
            said.contains("There is no --purge-state any more"),
            "{said}"
        );
        assert_eq!(said.contains("\"exit\":2"), args[0] == "--agent", "{said}");
    }
    assert_eq!(fs::read(chat).unwrap(), b"the user's");
}
