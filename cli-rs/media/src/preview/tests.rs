use super::*;
use crate::tests::{ACTIVE, png, project};
use base64::{Engine, engine::general_purpose::STANDARD};
use std::fs;

fn fake(_: &Snapshot) -> Result<Command> {
    let mut child = Command::new("/bin/sh");
    child
        .env_clear()
        .env("FRAME", STANDARD.encode(png()))
        .args([
            "-c",
            r#"
        while IFS= read -r command; do
            case "$command" in
                '["capture","open"]') printf '%s\t' "$FRAME" ;;
                '["capture","set","viewport","390","800"]') printf 'bad\t' ;;
                '[]'|'["click","@e1"]') ;;
                *) exit 1 ;;
            esac
            printf '%s\n' '{"controls":"page","measurements":{"width":390,"exampleLinkCount":1}}'
        done
    "#,
        ]);
    Ok(child)
}

#[test]
fn rotate_recover_compare_and_discard_pixels_after_edits() {
    let temp = project();
    let root = temp.path();
    let mut previews = Previews::default();
    let mut run = |op, args: Value| previews.run(root, op, &args, &ACTIVE, fake);
    let open = run("preview_open", json!({"path":"dist/index.html"})).unwrap();
    assert_eq!(open["ok"], true);
    let handle = open["handle"].clone();
    assert_eq!(handle.as_str().unwrap().len(), 16);
    let text = open["text"].as_str().unwrap();
    assert!(text.contains("plain text") && text.contains("unverified"));
    assert!(!text.contains("base64"));
    assert!(
        open["images"][0]
            .as_str()
            .unwrap()
            .starts_with("data:image/png;base64,")
    );
    for (action, field) in [
        ("viewport", "width"),
        ("type", "ref"),
        ("wheel", "dy"),
        ("key", "key"),
    ] {
        let error = run("preview_interact", json!({"action":action,"handle":handle})).unwrap_err();
        assert!(error.contains(field));
    }
    assert!(run("preview_inspect", json!({"handle":handle,"expected":390})).is_err());
    let moved = run(
        "preview_interact",
        json!({"handle":handle,"action":"viewport","width":390}),
    )
    .unwrap();
    assert_ne!(moved["handle"], handle);
    assert!(moved["images"].is_null());
    assert!(
        moved["text"]
            .as_str()
            .unwrap()
            .contains("Screenshot unavailable")
    );
    assert_eq!(run("preview_close", json!({"handle":handle})), Err(HANDLE));
    let comparison = run(
        "preview_inspect",
        json!({"handle":moved["handle"],"requirement":"mobile","metric":"width","expected":390}),
    )
    .unwrap();
    assert_eq!(comparison["reason"], "blocked");
    assert_eq!(comparison["ok"], false);
    fs::write(root.join("source"), "edit").unwrap();
    let stale = run(
        "preview_interact",
        json!({"handle":comparison["handle"],"action":"click","ref":"e1"}),
    )
    .unwrap();
    assert_eq!(stale["reason"], "stale");
    assert!(stale["images"].is_null());
    assert_eq!(
        run("preview_close", json!({"handle":stale["handle"]})).unwrap()["ok"],
        true
    );
    assert!(previews.views.is_empty());
}

#[test]
fn only_trusted_current_build_can_verify_numbers() {
    let temp = project();
    let root = temp.path();
    let mut previews = Previews::default();
    previews.bind(root, "dist").unwrap();
    let mut result = previews
        .run(root, "preview_open", &json!({"path":"dist"}), &ACTIVE, fake)
        .unwrap();
    for (metric, expected, status) in [
        ("width", 390, "verified"),
        ("width", 391, "failed"),
        ("y", 0, "blocked"),
    ] {
        let args = json!({"handle":result["handle"],"requirement":"phone","metric":metric,"expected":expected});
        result = previews
            .run(root, "preview_inspect", &args, &ACTIVE, fake)
            .unwrap();
        assert_eq!(result["reason"], status);
        assert_eq!(result["ok"], status == "verified");
    }
    previews.clear();
    assert!(previews.builds.is_empty());
    assert!(previews.views.is_empty());
}

#[test]
fn bounded_actions_and_known_keys_only() {
    for (args, want) in [
        (json!({"action":"key","key":"p"}), json!(["press", "p"])),
        (
            json!({"action":"wheel","dx":3000,"dy":-9000}),
            json!(["mouse", "wheel", "-2000", "2000"]),
        ),
        (
            json!({"action":"focus","ref":"@e1"}),
            json!(["focus", "@e1"]),
        ),
        (
            json!({"action":"type","ref":"e1","text":"--test"}),
            json!(["fill", "@e1", "--test"]),
        ),
        (
            json!({"action":"key","key":"Shift+Tab"}),
            json!(["press", "Shift+Tab"]),
        ),
        (json!({"action":"reload"}), json!(["reload"])),
    ] {
        assert_eq!(request("preview_interact", &args), Ok(want));
    }
    for args in [
        json!({"action":"open"}),
        json!({"action":"focus","ref":"body"}),
        json!({"action":"type","ref":"@e1","text":"a".repeat(513)}),
        json!({"action":"key","key":"F12"}),
        json!({"action":"viewport","width":0}),
    ] {
        assert!(request("preview_interact", &args).is_err());
    }
}

#[test]
fn at_capacity_only_an_outdated_copy_of_same_output_is_reclaimed() {
    let temp = project();
    let root = temp.path();
    let mut previews = Previews::default();
    let open = |previews: &mut Previews| {
        previews.run(root, "preview_open", &json!({"path":"dist"}), &ACTIVE, fake)
    };
    open(&mut previews).unwrap();
    open(&mut previews).unwrap();
    assert!(open(&mut previews).is_err());
    fs::write(root.join("dist/index.html"), "new").unwrap();
    let new = open(&mut previews).unwrap();
    assert_eq!(previews.views.len(), 2);
    assert_eq!(
        previews
            .views
            .values()
            .filter(|v| v.digest == new["build"])
            .count(),
        1
    );
}

#[test]
fn partial_response_and_expiry_reap_snapshot() {
    let tmp = project();
    let mut previews = Previews::default();
    let result = previews.run(
        tmp.path(),
        "preview_open",
        &json!({"path":"dist"}),
        &ACTIVE,
        |_| {
            let mut fake = Command::new("/bin/sh");
            fake.args(["-c", "read -r cmd; printf 'bad\\t{}'"]);
            Ok(fake)
        },
    );
    assert_eq!(result, Err(CLOSED));
    assert!(previews.views.is_empty());
    let copy = Snapshot::new(tmp.path(), "dist", false, &ACTIVE).unwrap();
    let folder = copy.dir.path().to_owned();
    let command = fake(&copy).unwrap();
    let mut view = View::start(copy, None, command, Duration::from_millis(5)).unwrap();
    view.timer.take().unwrap().join().unwrap();
    assert!(!folder.exists());
}

#[test]
fn launch_has_a_private_profile_network_and_minimal_environment() {
    let tmp = project();
    let copy = Snapshot::new(tmp.path(), "dist", false, &ACTIVE).unwrap();
    let runtime = Runtime {
        browser: "/tools/browser".into(),
        worker: "/tools/worker".into(),
    };
    let cmd = runtime.command(Path::new("/"), &copy);
    assert_eq!(cmd.get_program(), BWRAP);
    let args = cmd
        .get_args()
        .map(|s| s.to_str().unwrap())
        .collect::<Vec<_>>();
    assert_eq!(
        &args[..3],
        ["--unshare-all", "--die-with-parent", "--new-session"]
    );
    assert!(
        args.windows(3)
            .any(|v| v == ["--ro-bind", "/tools/worker", "/worker"])
    );
    assert!(args.windows(2).any(|v| v == ["--tmpfs", "/profile"]));
    assert_eq!(&args[args.len() - 2..], ["/worker", &copy.digest]);
    assert!(
        !args
            .iter()
            .any(|s| s.contains("python") || s.contains(tmp.path().to_str().unwrap()))
    );
    let env = cmd.get_envs().collect::<HashMap<_, _>>();
    assert_eq!(env.len(), 7);
    for (k, v) in [
        ("HOME", "/profile"),
        ("PULSE_SERVER", "unix:/nonexistent"),
        ("PIPEWIRE_REMOTE", "/nonexistent"),
    ] {
        assert_eq!(env[std::ffi::OsStr::new(k)].unwrap(), v);
    }
}

#[test]
fn the_browser_finds_its_libraries_where_the_system_has_them() {
    let tmp = project();
    let copy = Snapshot::new(tmp.path(), "dist", false, &ACTIVE).unwrap();
    let runtime = Runtime {
        browser: "/tools/browser".into(),
        worker: "/tools/worker".into(),
    };
    // All of them in one folder, and the loader in one of its own.
    for lib64 in ["usr/lib", "usr/lib64"] {
        let system = tempfile::tempdir().unwrap();
        for (at, to) in [("lib", "usr/lib"), ("lib64", lib64), ("bin", "usr/bin")] {
            std::os::unix::fs::symlink(to, system.path().join(at)).unwrap();
        }
        let cmd = runtime.command(system.path(), &copy);
        let args: Vec<_> = cmd.get_args().map(|s| s.to_str().unwrap()).collect();
        let shown = "--ro-bind /usr /usr --symlink usr/lib /lib";
        let expected = format!(
            "{shown} --symlink {lib64} /lib64 --symlink usr/bin /bin --ro-bind /etc/fonts /etc/fonts"
        );
        assert_eq!(args[3..18].join(" "), expected);
    }
}

#[test]
fn changed_source_suppresses_captured_pixels_and_blocks_a_previously_verified_assertion() {
    let tmp = project();
    let mut previews = Previews::default();
    previews.bind(tmp.path(), "dist").unwrap();
    let launch = |_: &Snapshot| {
        let mut cmd = Command::new("/bin/sh");
        cmd.env_clear().env("FRAME", STANDARD.encode(png())).args([
            "-c",
            r#"
            while IFS= read -r cmd; do
                printf '%s\t%s\n' "$FRAME" '{"measurements":{"width":800}}'
            done
        "#,
        ]);
        Ok(cmd)
    };
    let first = previews
        .run(
            tmp.path(),
            "preview_open",
            &json!({"path":"dist"}),
            &ACTIVE,
            launch,
        )
        .unwrap();
    assert!(first["images"][0].is_string());
    fs::write(tmp.path().join("dist/index.html"), "new").unwrap();
    let second = previews
        .run(
            tmp.path(),
            "preview_inspect",
            &json!({"handle":first["handle"],
        "metric":"width","expected":800,"requirement":"viewport","screenshot":true}),
            &ACTIVE,
            launch,
        )
        .unwrap();
    assert_eq!(second["reason"], "blocked");
    assert_eq!(second["ok"], false);
    assert!(second["images"].is_null());
}

#[test]
fn a_cancelled_observation_terminates_the_unresponsive_worker() {
    let tmp = project();
    let mut previews = Previews::default();
    let cancelled = AtomicBool::new(false);
    let result = std::thread::scope(|scope| {
        scope.spawn(|| {
            thread::sleep(Duration::from_millis(60));
            cancelled.store(true, std::sync::atomic::Ordering::Release);
        });
        previews.run(
            tmp.path(),
            "preview_open",
            &json!({"path":"dist"}),
            &cancelled,
            |_| {
                let mut cmd = Command::new("/bin/sh");
                cmd.args(["-c", "read -r command; read -r wait"]);
                Ok(cmd)
            },
        )
    });
    assert_eq!(result, Err(crate::CANCELLED));
    assert!(previews.views.is_empty());
}
