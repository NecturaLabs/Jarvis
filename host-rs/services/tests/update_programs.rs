//! The builds of the Rust programs in an update of Jarvis: the new one is in use after it, and the
//! old one after an update that went back.

mod held;
mod laid_out;
mod updating;

use std::{
    fs::{self, Permissions},
    os::unix::fs::PermissionsExt as _,
    path::Path,
};

use jarvis_program::build::{HOST, digest};
use jarvis_services::{builds, update::has_programs};
use serde_json::{Value, json};
use updating::{go, lay_out, script, with_steps};

/// Two versions with sources of their own, the first of them in the checkout.
const VERSIONS: &str = r#"
mkdir -p remote/contracts remote/host-rs remote/cli-rs
echo mine >remote/cli-rs/README.md
echo '{"programs": ["jarvis-web"], "sources": ["host-rs/main.rs"], "left_out": []}' >remote/contracts/programs.json
echo target/ >remote/host-rs/.gitignore
echo one >remote/host-rs/main.rs
commit remote 'the third'
git -C jarvis pull --quiet
echo two >remote/host-rs/main.rs
commit remote 'the fourth'
"#;

/// Puts a build of the sources in `of` beside those of the checkout, and returns its digest.
fn build(root: &Path, of: &Path) -> String {
    let digest = digest(of, &HOST).unwrap();
    let folder = root.join("host-rs/target/programs").join(&digest);
    fs::create_dir_all(&folder).unwrap();
    let program = folder.join("jarvis-web");
    let text = format!("#!/bin/sh\necho jarvis-web 0.1.0 protocol 1 sources {digest}\n");
    fs::write(&program, text).unwrap();
    fs::set_permissions(program, Permissions::from_mode(0o755)).unwrap();
    digest
}

/// Makes an update, and returns the build that is in use by then, the old one and the new one.
fn updated(at: Value) -> (Value, String, String, String) {
    let home = tempfile::tempdir().unwrap();
    let path = home.path().to_str().unwrap();
    let case = json!({"asked": ["apply"], "begin": VERSIONS, "at": at,
        "units": {"jarvis.service": "active", "jarvis-strata.service": "active"}});
    lay_out(path, &case, &Value::Null);
    let root = home.path().join("jarvis");
    let old = build(&root, &root);
    builds::put_in_use(&root, &old, None).unwrap();
    let new = build(&root, &home.path().join("remote"));
    let got = go(path, &case);
    for digest in [&old, &new] {
        // The one is the way back, the other spares the next try a download.
        assert!(root.join("host-rs/target/programs").join(digest).is_dir());
    }
    (
        got["code"].clone(),
        builds::in_use(&root).unwrap(),
        old,
        new,
    )
}

#[test]
fn the_programs_change_with_the_version_and_go_back_with_it() {
    let (code, used, old, new) = updated(json!({}));
    assert_ne!(old, new);
    assert_eq!((code, used), (0.into(), new));
    for call in [
        "uv sync --locked.1",
        "jarvis-ctl health.1",
        "jarvis-ctl ready strata voice.1",
    ] {
        let (code, used, old, _new) = updated(json!({call: "exit 1"}));
        assert_eq!((code, used), (1.into(), old), "{call}");
    }
}

/// An update that was pulled by hand, or that Cargo builds once the services run.
#[test]
fn the_updated_jarvis_gets_the_programs_that_are_not_there() {
    let home = tempfile::tempdir().unwrap();
    let path = home.path().to_str().unwrap();
    let case = json!({"begin": VERSIONS});
    lay_out(path, &case, &Value::Null);
    let root = home.path().join("jarvis");
    let asked = |quiet| with_steps(path, quiet, |steps| has_programs(steps, &root));

    // Nothing here can get them: there is no `curl`, `gh` or Cargo.
    let (there, told) = asked(true);
    assert!(!there);
    let err = told["err"].as_str().unwrap();
    assert!(
        err.contains("the Rust programs are not the ones this version needs"),
        "{err}"
    );
    assert_eq!(told["audited"][0]["event"], "host-programs");
    assert_eq!(told["audited"][0]["result"], "missing");

    // One that lies there is of a build that was had before.
    let digest = build(&root, &root);
    let (there, told) = asked(false);
    assert!(there, "{told}");
    let out = told["out"].as_str().unwrap();
    assert!(
        out.ends_with("uses the new ones after a restart\n"),
        "{out}"
    );
    let noted = json!([{"event": "host-programs", "result": "ready"}]);
    assert_eq!(told["audited"], noted);
    assert_eq!(builds::in_use(&root), Some(digest));

    // There is nothing to say or to note once they are.
    let nothing = json!({"out": "", "err": "", "audited": []});
    assert_eq!(asked(false), (true, nothing.clone()));

    // A version from before there was a list of them has none.
    fs::remove_file(root.join("contracts/programs.json")).unwrap();
    assert_eq!(asked(false), (true, nothing));
}

/// The versions before this one did their part of an update in Python.
#[test]
fn a_version_that_did_its_part_in_python_is_asked_there() {
    let begin = r#"
        mkdir -p remote/contracts
        echo '{"own": {"updated": "the old way"}}' >remote/contracts/updates.json
        commit remote 'the third'
        git -C jarvis pull --quiet
        echo '{"own": {}}' >remote/contracts/updates.json
        commit remote 'the fourth'
    "#;
    let case = json!({"asked": ["apply"], "begin": begin,
        "at": {"jarvis-ctl health.1": "exit 1"},
        "units": {"jarvis.service": "active", "jarvis-strata.service": "active"}});
    let home = tempfile::tempdir().unwrap();
    let home = home.path().to_str().unwrap();
    script(home, "jarvis/.venv/bin/python", "updated.sh");
    lay_out(home, &case, &Value::Null);

    let got = go(home, &case);

    assert_eq!(got["code"], 1);
    let calls = got["calls"].as_array().unwrap().iter();
    let calls: Vec<_> = calls.filter_map(Value::as_str).collect();
    let new = "{home}/jarvis/host-rs/target/release/jarvis-ctl health";
    let old = "{home}/jarvis/.venv/bin/python ready strata voice";
    assert!(calls.contains(&new) && calls.contains(&old), "{calls:?}");
}
