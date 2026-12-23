use super::*;

#[test]
fn native_fallbacks_ignore_relative_roots_and_host_settings() {
    let home = tempfile::tempdir().unwrap();
    let root = home.path();
    for (os, config, state, cache) in [
        ("linux", ".config", ".local/state", ".cache/jarvis"),
        (
            "macos",
            "Library/Application Support",
            "Library/Application Support",
            "Library/Caches/jarvis",
        ),
        (
            "windows",
            "AppData/Roaming",
            "AppData/Local",
            "AppData/Local/jarvis/Cache",
        ),
    ] {
        let host = root.join(config).join("jarvis-host");
        fs::create_dir_all(&host).unwrap();
        fs::write(host.join(CONFIG), "invalid host configuration").unwrap();
        for entry in [None, Some(""), Some("relative")] {
            let p = Profile::open_with(root, os, |_| entry.map(PathBuf::from)).unwrap();
            assert_eq!(p.config, root.join(config).join("jarvis"));
            assert_eq!(p.state, root.join(state).join("jarvis"));
            assert_eq!(p.cache, root.join(cache));
            assert!(p.settings.is_empty());
            assert!(!p.config.exists());
        }
    }
}

#[test]
fn absolute_xdg_roots_take_precedence_independently() {
    let home = tempfile::tempdir().unwrap();
    let root = home.path();
    let config = root.join("config");
    fs::create_dir_all(config.join("jarvis")).unwrap();
    fs::write(
        config.join("jarvis/config.toml"),
        "[client]\neffort='low'\n",
    )
    .unwrap();
    for os in ["linux", "windows", "macos"] {
        let p = Profile::open_with(root, os, |key| match key {
            "XDG_CONFIG_HOME" => Some(config.clone()),
            "XDG_STATE_HOME" => Some(root.join("state")),
            "XDG_CACHE_HOME" => Some(root.join("cache")),
            _ => Some(root.join("appdata")),
        })
        .unwrap();
        assert_eq!(p.config, config.join("jarvis"));
        assert_eq!(p.effort(), "low");
        assert_eq!(p.state, root.join("state/jarvis"));
        assert_eq!(p.cache, root.join("cache/jarvis"));
    }
    for custom_state in [false, true] {
        let p = Profile::open_with(root, "windows", |key| match key {
            "APPDATA" => Some(root.join("roaming")),
            "LOCALAPPDATA" => Some(root.join("local")),
            "XDG_STATE_HOME" if custom_state => Some(root.join("state")),
            _ => Some("relative".into()),
        })
        .unwrap();
        assert_eq!(p.config, root.join("roaming/jarvis"));
        assert_eq!(
            p.state,
            root.join(if custom_state {
                "state/jarvis"
            } else {
                "local/jarvis"
            })
        );
        assert_eq!(p.cache, p.state.join("Cache"));
    }
}

#[test]
fn invalid_editor_deadlines_cannot_disable_the_timeout() {
    for value in ["-1", "86400.5", "nan", "inf", "true"] {
        let settings = format!("[chat]\nask_timeout_s={value}").parse().unwrap();
        assert!(validate(&settings).is_err(), "{value}");
    }
    for value in ["0", "0.1", "86400"] {
        let settings = format!("[chat]\nask_timeout_s={value}").parse().unwrap();
        assert!(validate(&settings).is_ok(), "{value}");
    }
}

/// `tests/test_shared_files.py` holds Python's `write_private` to the same file.
#[cfg(unix)]
#[test]
fn a_private_file_is_written_as_the_shared_cases_say() {
    use std::os::unix::fs::{PermissionsExt, symlink};
    fn list(folder: &Path, root: &Path, found: &mut serde_json::Map<String, serde_json::Value>) {
        for entry in fs::read_dir(folder).unwrap() {
            let path = entry.unwrap().path();
            let meta = path.symlink_metadata().unwrap();
            let name = path.strip_prefix(root).unwrap().to_str().unwrap();
            let mode = format!("{:04o}", meta.permissions().mode() & 0o777);
            found.insert(name.to_owned(), mode.into());
            if meta.is_dir() {
                list(&path, root, found);
            }
        }
    }
    let cases: serde_json::Value =
        serde_json::from_str(include_str!("../../../contracts/cases/private_files.json")).unwrap();
    for case in cases["cases"].as_array().unwrap() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        for (name, kind) in case["before"].as_object().unwrap() {
            let (path, kind) = (root.join(name), kind.as_str().unwrap());
            if let Some(target) = kind.strip_prefix("-> ") {
                symlink(root.join(target), &path).unwrap();
                continue;
            }
            if name.ends_with('/') {
                fs::create_dir(&path).unwrap();
            } else {
                fs::write(&path, "old").unwrap();
            }
            let mode = u32::from_str_radix(kind, 8).unwrap();
            fs::set_permissions(&path, fs::Permissions::from_mode(mode)).unwrap();
        }
        let path = root.join(case["path"].as_str().unwrap());
        let written = atomic(&path, b"new");
        assert_eq!(written.is_err(), case["refused"] == true, "{case}");
        if written.is_ok() {
            assert_eq!(fs::read_to_string(&path).unwrap(), "new", "{case}");
        }
        let mut after = serde_json::Map::new();
        list(root, root, &mut after);
        assert_eq!(serde_json::Value::from(after), case["after"], "{case}");
        if let Ok(other) = fs::read_to_string(root.join("other")) {
            assert_eq!(other, "old", "{case}");
        }
    }
}
