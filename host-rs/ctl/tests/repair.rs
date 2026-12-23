//! `jarvis-ctl repair`, which `install.sh --programs` asks of the build before a damaged one.
//!
//! By itself: a script that was just written cannot be run while another test starts a program, which
//! has the script's file open for a moment.

use std::{
    fs,
    io::Write as _,
    os::unix::fs::{PermissionsExt as _, symlink},
    path::{Path, PathBuf},
    process::Command,
};

use jarvis_program::build::{HOST, digest};

/// A checkout with one commit, and a build of its sources that says so.
fn checkout(home: &Path) -> PathBuf {
    let root = home.join("a check out");
    let listed = r#"{"programs": ["jarvis-ctl"], "sources": ["contracts"], "left_out": []}"#;
    fs::create_dir_all(root.join("contracts")).unwrap();
    fs::write(root.join("contracts/programs.json"), listed).unwrap();
    for folder in ["host-rs", "cli-rs"] {
        fs::create_dir(root.join(folder)).unwrap();
        fs::write(root.join(folder).join("Cargo.toml"), "").unwrap();
    }
    for args in [
        &["init", "-q"][..],
        &["add", "contracts", "host-rs", "cli-rs"],
        &["commit", "-q", "-m", "first"],
    ] {
        let mut git = Command::new("git");
        git.args(["-c", "user.name=x", "-c", "user.email=x@example.com"])
            .args(args)
            .current_dir(&root)
            .env("GIT_CONFIG_GLOBAL", "/dev/null")
            .env_remove("GIT_DIR")
            .env_remove("GIT_INDEX_FILE");
        assert!(git.status().unwrap().success());
    }
    let digest = digest(&root, &HOST).unwrap();
    let build = root.join("host-rs/target/programs").join(&digest);
    fs::create_dir_all(&build).unwrap();
    let text = format!("#!/bin/sh\necho jarvis-ctl 0.1.0 protocol 1 sources {digest}\n");
    let mut program = fs::File::create(build.join("jarvis-ctl")).unwrap();
    program.write_all(text.as_bytes()).unwrap();
    program
        .set_permissions(fs::Permissions::from_mode(0o755))
        .unwrap();
    root
}

#[test]
fn a_repair_needs_no_network_for_a_build_that_is_here_and_says_why_it_cannot() {
    let home = tempfile::tempdir().unwrap();
    let root = checkout(home.path());
    let builds = root.join("host-rs/target/programs");
    fs::create_dir(builds.join("0".repeat(64))).unwrap(); // the build before, which stays
    let environment = root.join(".venv");
    // Git alone is to be had, so that nothing can be fetched.
    let tools = home.path().join("tools");
    fs::create_dir(&tools).unwrap();
    symlink("/usr/bin/git", tools.join("git")).unwrap();
    let repair = || {
        let mut command = Command::new(env!("CARGO_BIN_EXE_jarvis-ctl"));
        command.arg("repair").arg(&environment).env_clear();
        command.env("HOME", home.path()).env("PATH", &tools);
        command.output().unwrap()
    };

    let done = repair();
    let said = String::from_utf8_lossy(&done.stderr);
    assert_eq!((done.status.code(), &*said), (Some(0), ""));
    let program = root.join("host-rs/target/release/jarvis-ctl");
    let real = fs::canonicalize(&program).unwrap();
    assert!(real.starts_with(&builds));
    assert!(builds.join("0".repeat(64)).is_dir());

    let folder = home.path().join(".local/state/jarvis-host");
    let lock = fs::File::open(folder.join("update.lock")).unwrap();
    lock.lock().unwrap();
    assert_eq!(repair().status.code(), Some(75));
    lock.unlock().unwrap();

    fs::write(&real, "cut short").unwrap();
    let done = repair();
    assert_eq!(done.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&done.stderr).contains("without GitHub's gh"));
    assert_eq!(fs::read(&program).unwrap(), b"cut short");
}
