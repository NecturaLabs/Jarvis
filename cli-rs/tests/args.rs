//! Drive the native argument parser and config writer in a disposable, signed-out home.
use serde_json::Value;
use std::fs;
use std::path::Path;
use std::process::{Command, Stdio};

fn invoke(home: &Path, args: &[&str], expected: i32) -> Value {
    let result = Command::new(env!("CARGO_BIN_EXE_jarvis-rs"))
        .args(args)
        .current_dir(home)
        .env("HOME", home)
        .env("XDG_CONFIG_HOME", home.join("config"))
        .env("XDG_STATE_HOME", home.join("state"))
        .env("XDG_CACHE_HOME", home.join("cache"))
        .env("PIPEWIRE_REMOTE", "/nonexistent")
        .env("PULSE_SERVER", "unix:/nonexistent")
        .env("JARVIS_AGENT_FORMAT", "true")
        .stdin(Stdio::null())
        .output()
        .unwrap();
    assert_eq!(result.status.code(), Some(expected), "{result:?}");
    assert!(result.stderr.is_empty());
    assert_eq!(result.stdout.iter().filter(|&&b| b == b'\n').count(), 1);
    let response: Value = serde_json::from_slice(&result.stdout).unwrap();
    assert_eq!(response["exit"], expected);
    assert_eq!(response["ok"], expected == 0);
    response
}

#[test]
fn parser_and_option_errors_have_different_command_names() {
    let home = tempfile::tempdir().unwrap();
    let parse = invoke(home.path(), &["--effort", "huge", "tools"], 2);
    assert_eq!(parse["command"], "--effort");
    let text = parse["error"].as_str().unwrap();
    assert!(text.starts_with("usage: jarvis [-h]"));
    assert!(text.ends_with(
        "argument --effort: invalid choice: 'huge' (choose from 'none', 'low', 'medium', 'high')"
    ));
    let conflict = invoke(home.path(), &["--resume", "id", "-c", "tools"], 2);
    assert_eq!(conflict["command"], "tools");
    assert_eq!(
        conflict["error"],
        "jarvis: choose either --resume or --continue"
    );
    let misplaced = invoke(home.path(), &["tools", "--yolo"], 2);
    assert!(
        misplaced["error"]
            .as_str()
            .unwrap()
            .ends_with("unrecognized arguments: --yolo")
    );
    assert!(home.path().read_dir().unwrap().next().is_none());
}

#[test]
fn invalid_config_cannot_be_overwritten_or_leak_source_lines() {
    let home = tempfile::tempdir().unwrap();
    let config = home.path().join("config/jarvis/config.toml");
    fs::create_dir_all(config.parent().unwrap()).unwrap();
    let raw = "# preserved\n[client\nprivate = 'never echo this'\n";
    fs::write(&config, raw).unwrap();
    let fail = invoke(home.path(), &["server", "--reset"], 1);
    let msg = fail["error"].as_str().unwrap();
    assert!(msg.ends_with("Expected ']' at the end of a table declaration (at line 2, column 8)"));
    assert!(!msg.contains("never echo"));
    assert_eq!(fs::read_to_string(&config).unwrap(), raw);
    let help = invoke(home.path(), &["help"], 0);
    assert!(
        help["output"]
            .as_str()
            .unwrap()
            .starts_with("usage: jarvis ")
    );
}

#[test]
fn config_edits_preserve_comments_and_share_the_python_lock() {
    let home = tempfile::tempdir().unwrap();
    let dir = home.path().join("config/jarvis");
    let config = dir.join("config.toml");
    fs::create_dir_all(&dir).unwrap();
    fs::write(&config, "# custom\n[client]\neffort = 'medium' # keep\n").unwrap();
    invoke(home.path(), &["server", "https://EXAMPLE.org/"], 0);
    let prefix = "# custom\nschema_version = 4\n\n[client]\neffort = 'medium' # keep\n";
    assert_eq!(
        fs::read_to_string(&config).unwrap(),
        format!("{prefix}server_url = \"https://example.org\"\n")
    );
    assert!(dir.join(".config.toml.lock").is_file());
    invoke(home.path(), &["server", "--reset"], 0);
    assert_eq!(fs::read_to_string(&config).unwrap(), prefix);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        for (name, mode) in [
            ("", 0o700),
            ("config.toml", 0o600),
            (".config.toml.lock", 0o600),
        ] {
            assert_eq!(
                dir.join(name).metadata().unwrap().permissions().mode() & 0o777,
                mode
            );
        }
    }
}

#[cfg(unix)]
#[test]
fn config_lock_and_config_file_refuse_symlinks() {
    let home = tempfile::tempdir().unwrap();
    let dir = home.path().join("config/jarvis");
    fs::create_dir_all(&dir).unwrap();
    let target = home.path().join("original");
    fs::write(&target, "# do not touch\n").unwrap();
    for name in [".config.toml.lock", "config.toml"] {
        let link = dir.join(name);
        std::os::unix::fs::symlink(&target, &link).unwrap();
        invoke(home.path(), &["server", "https://example.org/"], 1);
        assert!(link.is_symlink());
        assert_eq!(fs::read_to_string(&target).unwrap(), "# do not touch\n");
        fs::remove_file(link).unwrap();
    }
}

#[test]
fn invalid_client_or_tool_policy_is_never_silently_ignored() {
    let home = tempfile::tempdir().unwrap();
    let dir = home.path().join("config/jarvis");
    fs::create_dir_all(&dir).unwrap();
    for config in [
        "[client]\nserver_url = 123\n",
        "[client]\neffort = 'huge'\n",
        "[boundaries.classes]\nread_file = 'sometimes'\n",
        "[boundaries]\nclasses = false\n",
        "schema_version = 999\n",
    ] {
        fs::write(dir.join("config.toml"), config).unwrap();
        let data = invoke(home.path(), &["tools"], 1);
        assert!(data["error"].as_str().unwrap().contains("config.toml:"));
        assert!(!dir.join(".config.toml.lock").exists());
    }
}

#[test]
fn normalized_config_url_is_read_without_writes() {
    let home = tempfile::tempdir().unwrap();
    let dir = home.path().join("config/jarvis");
    let raw = "[client]\nserver_url = 'https://EXAMPLE.org/gateway///'\n";
    fs::create_dir_all(&dir).unwrap();
    fs::write(dir.join("config.toml"), raw).unwrap();
    let data = invoke(home.path(), &["server"], 0);
    assert_eq!(data["configured"], "https://example.org/gateway");
    assert_eq!(fs::read_to_string(dir.join("config.toml")).unwrap(), raw);
    assert!(!dir.join(".config.toml.lock").exists());
}

#[test]
fn distinguish_empty_values_and_collect_unrecognized_arguments() {
    let home = tempfile::tempdir().unwrap();
    for (args, trailing) in [
        (&["-V"][..], "unrecognized arguments: -V"),
        (
            &["status", "--effort", "high"],
            "unrecognized arguments: --effort high",
        ),
        (
            &["--stray", "--extra", "status"],
            "unrecognized arguments: --stray --extra",
        ),
        (
            &["archive", "--stray"],
            "the following arguments are required: output",
        ),
        (
            &["--effort="],
            "invalid choice: '' (choose from 'none', 'low', 'medium', 'high')",
        ),
        (&["--effort"], "argument --effort: expected one argument"),
        (
            &["memory", "--unused", ""],
            "argument --unused: '' is not a number of days, one or more",
        ),
    ] {
        let reply = invoke(home.path(), args, 2);
        assert!(
            reply["error"].as_str().unwrap().ends_with(trailing),
            "{reply}"
        );
    }
}

#[test]
fn editing_config_retains_nested_sections_quotes_and_unterminated_comments() {
    let home = tempfile::tempdir().unwrap();
    let dir = home.path().join("config/jarvis");
    fs::create_dir_all(&dir).unwrap();
    for (raw, expected) in [
        (
            "# heading",
            "# heading\nschema_version = 4\n\n[client]\nserver_url = \"https://example.org\"\n",
        ),
        (
            "# label\n[boundaries.classes]\nread_file='deny'\n",
            "# label\nschema_version = 4\n\n[boundaries.classes]\nread_file='deny'\n\n[client]\nserver_url = \"https://example.org\"\n",
        ),
        (
            "[client]\nserver_url = 'https://old.example.org' # keep\n",
            "schema_version = 4\n\n[client]\nserver_url = 'https://example.org' # keep\n",
        ),
    ] {
        fs::write(dir.join("config.toml"), raw).unwrap();
        invoke(home.path(), &["server", "https://example.org"], 0);
        assert_eq!(
            fs::read_to_string(dir.join("config.toml")).unwrap(),
            expected
        );
    }
}

#[test]
fn background_check_switch_is_a_valid_boolean_client_setting() {
    let home = tempfile::tempdir().unwrap();
    let config = home.path().join("config/jarvis/config.toml");
    fs::create_dir_all(config.parent().unwrap()).unwrap();
    for choice in ["true", "false"] {
        fs::write(&config, format!("[client]\nbackground_checks = {choice}\n")).unwrap();
        invoke(home.path(), &["server"], 0);
    }
    fs::write(&config, "[client]\nbackground_checks = 'false'\n").unwrap();
    let error = invoke(home.path(), &["server"], 1);
    assert!(
        error["error"]
            .as_str()
            .unwrap()
            .contains("client.background_checks")
    );
}

#[test]
fn callers_get_the_client_only_alone_switched_on_and_with_an_app_named() {
    let home = tempfile::tempdir().unwrap();
    let config = home.path().join("config/jarvis/config.toml");
    fs::create_dir_all(config.parent().unwrap()).unwrap();
    let run = |args: &[&str], code: i32| {
        let result = Command::new(env!("CARGO_BIN_EXE_jarvis-rs"))
            .args(args)
            .current_dir(home.path())
            .env("HOME", home.path())
            .env("XDG_CONFIG_HOME", home.path().join("config"))
            .env("XDG_STATE_HOME", home.path().join("state"))
            .env("XDG_CACHE_HOME", home.path().join("cache"))
            .env("PIPEWIRE_REMOTE", "/nonexistent")
            .env("PULSE_SERVER", "unix:/nonexistent")
            .env_remove("JARVIS_AGENT_FORMAT")
            .stdin(Stdio::null())
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(code), "{args:?} {result:?}");
        String::from_utf8(result.stderr).unwrap()
    };
    let on = "[pc_audio]\nenabled = true\napps = ['discord']\n";
    fs::write(&config, on).unwrap();
    // Nothing leads into the mode from another one, or from it into another.
    for with in [
        &["--yolo"][..],
        &["--yolofr"],
        &["--read-only"],
        &["--listen"],
        &["--no-voice"],
        &["--continue"],
        &["--resume", "12345678"],
        &["--folder", "."],
        &["-p", "hello"],
        &["tools"],
        &["listen"],
        &["acp"],
    ] {
        let said = run(&[&["--pc-audio"], with].concat(), 2);
        assert!(
            said.contains("use --pc-audio on its own"),
            "{with:?}: {said}"
        );
    }
    let linux = cfg!(all(target_os = "linux", feature = "voice"));
    for effort in [&[][..], &["--effort", "low"]] {
        let said = run(
            &[&["--pc-audio"], effort].concat(),
            if linux { 2 } else { 1 },
        );
        let why = if linux {
            "needs a terminal"
        } else {
            "needs Linux"
        };
        assert!(said.contains(why), "{said}");
    }
    for off in [
        "",
        "[pc_audio]\nenabled = true\napps = []\n",
        "[pc_audio]\napps = ['discord']\n",
    ] {
        fs::write(&config, off).unwrap();
        let said = run(&["--pc-audio"], 1);
        assert!(
            !linux || said.contains("--pc-audio is off. Set `enabled = true`"),
            "{said}"
        );
    }
    for (wrong, key) in [
        ("enabled = 'yes'", "pc_audio.enabled"),
        ("apps = 'discord'", "pc_audio.apps"),
        ("apps = ['']", "pc_audio.apps"),
        ("apps = [1]", "pc_audio.apps"),
        ("everything = true", "pc_audio.everything"),
    ] {
        fs::write(&config, format!("[pc_audio]\n{wrong}\n")).unwrap();
        let said = run(&["server"], 1);
        assert!(said.contains(key), "{wrong}: {said}");
    }
}
