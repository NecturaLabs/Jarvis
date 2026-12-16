//! Exercise the actual offline signing CLI with a disposable key and six tiny
//! payloads. These files are never run as native clients.
use jarvis_distribution::bundle::{Manifest, TARGETS, hash_reader, launcher_path, unpack};
use std::{
    fs::{self, File},
    path::Path,
    process::{Command, Stdio},
};

fn tool() -> Command {
    Command::new(env!("CARGO_BIN_EXE_jarvis-package"))
}

#[test]
fn signs_immutable_six_target_archives_and_pins_both_bootstraps() {
    let tmp = tempfile::tempdir().unwrap();
    let root = tmp.path();
    let key = root.join("fixture.der");
    assert!(
        tool()
            .arg("fixture-key")
            .arg(&key)
            .status()
            .unwrap()
            .success()
    );
    let public = tool()
        .arg("public-key")
        .stdin(File::open(&key).unwrap())
        .output()
        .unwrap();
    assert!(public.status.success());
    let key_bytes = hex::decode(String::from_utf8(public.stdout).unwrap().trim()).unwrap();
    let input = root.join("input");
    let payload = root.join("client");
    let launcher = root.join("launcher");
    let docs = root.join("doc");
    fs::write(&payload, b"test client").unwrap();
    fs::write(&launcher, b"test launcher").unwrap();
    fs::write(&docs, b"test documentation").unwrap();
    let pack = |target: &str, dir: &Path| {
        tool()
            .args(["archive", target])
            .arg(&payload)
            .arg(&launcher)
            .arg(&docs)
            .arg(&docs)
            .arg(dir)
            .stderr(Stdio::null())
            .status()
            .unwrap()
            .success()
    };
    for t in TARGETS {
        assert!(pack(t, &input));
        assert!(!pack(t, &input));
    }
    let site = root.join("signed site");
    let url = "https://example.invalid/cli";
    assert!(
        tool()
            .args(["sign", "0.10.0", "91", url])
            .arg(&input)
            .arg(&site)
            .stdin(File::open(&key).unwrap())
            .status()
            .unwrap()
            .success()
    );
    let signed = fs::read(site.join("latest.json")).unwrap();
    let manifest = Manifest::verify(&signed, &key_bytes, url).unwrap();
    assert_eq!(manifest.artifacts.len(), 6);
    for t in TARGETS {
        let a = manifest.artifact(t).unwrap();
        let archive = site.join(a.archive_path());
        assert_eq!(archive.metadata().unwrap().len(), a.size);
        assert_eq!(
            hash_reader(File::open(&archive).unwrap()).unwrap(),
            a.sha256
        );
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(
            unpack(File::open(archive).unwrap(), t, dir.path()).unwrap(),
            a.client_sha256
        );
        assert_eq!(
            fs::read(site.join(launcher_path(t, &a.launcher_sha256))).unwrap(),
            b"test launcher"
        );
        let script = if t.ends_with("-msvc") {
            "install.ps1"
        } else {
            "install.sh"
        };
        let text = fs::read_to_string(site.join(script)).unwrap();
        assert!(text.contains(url) && text.contains(t) && text.contains(&a.launcher_sha256));
        assert!(!text.contains("@SOURCE@"));
        for forbidden in [
            "sudo ",
            "uv tool ",
            "npm ",
            "python ",
            "UseDefaultCredentials = $true",
        ] {
            assert!(!text.contains(forbidden));
        }
    }
    let another = root.join("again");
    assert!(pack(TARGETS[0], &another));
    let name = format!("jarvis-{}.tar.gz", TARGETS[0]);
    assert_eq!(
        fs::read(another.join(&name)).unwrap(),
        fs::read(input.join(name)).unwrap()
    );
    assert!(!site.join("fixture.der").exists());
}
