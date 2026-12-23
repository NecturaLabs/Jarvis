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
use jarvis_services::builds;
use serde_json::{Value, json};
use updating::{go, lay_out};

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
        "python health.1",
        "python ready strata voice.1",
    ] {
        let (code, used, old, _new) = updated(json!({call: "exit 1"}));
        assert_eq!((code, used), (1.into(), old), "{call}");
    }
}
