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
