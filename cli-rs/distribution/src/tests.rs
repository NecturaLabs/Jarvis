//! Offline fixtures. No tests use the real client, profile or registry.
use super::*;
use bundle::{Artifact, Envelope, Manifest, TARGETS, client_name, sha256};
use feed::Origin;
use flate2::{Compression, write::GzEncoder};
use ring::signature::{Ed25519KeyPair, KeyPair};
use std::{fs, path::PathBuf};
use tempfile::TempDir;

const SOURCE: &str = "https://example.invalid/native";
const LAUNCHER: &[u8] = b"stand-in for a checksum-pinned launcher";
const TARGET: &str = if cfg!(windows) {
    TARGETS[4]
} else {
    TARGETS[0]
};

struct Fixture {
    temp: TempDir,
    site: Install,
    key: Ed25519KeyPair,
    feed: PathBuf,
}

fn key() -> Ed25519KeyPair {
    let der = Ed25519KeyPair::generate_pkcs8(&ring::rand::SystemRandom::new()).unwrap();
    Ed25519KeyPair::from_pkcs8(der.as_ref()).unwrap()
}

fn sign(key: &Ed25519KeyPair, manifest: &Manifest) -> Vec<u8> {
    let signed = serde_json::to_string(manifest).unwrap();
    let signature = hex::encode(key.sign(signed.as_bytes()).as_ref());
    serde_json::to_vec(&Envelope { signed, signature }).unwrap()
}

fn pack(program: &[u8], identity: &str, kind: tar::EntryType) -> Vec<u8> {
    let mut tar = tar::Builder::new(GzEncoder::new(vec![], Compression::fast()));
    for (name, bytes, kind) in [
        (format!("bin/{}", client_name(TARGET)), program, kind),
        (
            "LICENSE".to_owned(),
            b"fixture licence",
            tar::EntryType::Regular,
        ),
        (
            "README.md".to_owned(),
            identity.as_bytes(),
            tar::EntryType::Regular,
        ),
    ] {
        let mut h = tar::Header::new_ustar();
        h.set_entry_type(kind);
        h.set_size(bytes.len() as u64);
        h.set_cksum();
        tar.append_data(&mut h, name, bytes).unwrap();
    }
    tar.into_inner().unwrap().finish().unwrap()
}

impl Fixture {
    fn new() -> Self {
        let temp = tempfile::tempdir().unwrap();
        let key = key();
        let site = Install {
            root: temp.path().join(".jarvis-rs"),
            origin: Origin {
                source: SOURCE.to_owned(),
                key: key.public_key().as_ref().try_into().unwrap(),
                target: TARGET,
            },
        };
        let feed = temp.path().join("signed files");
        fs::create_dir(&feed).unwrap();
        fs::write(temp.path().join("launcher"), LAUNCHER).unwrap();
        Self {
            temp,
            site,
            key,
            feed,
        }
    }

    fn write_release(&self, build: u64, reported: u64) -> Manifest {
        let program = fixture_program(self.temp.path());
        let bytes = pack(
            &program,
            &self.site.origin.identity("0.10.0", reported),
            tar::EntryType::Regular,
        );
        let a = Artifact {
            target: TARGET.into(),
            size: bytes.len() as u64,
            sha256: sha256(&bytes),
            client_sha256: sha256(&program),
            launcher_sha256: sha256(LAUNCHER),
        };
        let path = self.feed.join(a.archive_path());
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, bytes).unwrap();
        let m = Manifest {
            schema: 1,
            source: SOURCE.into(),
            version: "0.10.0".into(),
            build,
            artifacts: vec![a],
        };
        fs::write(self.feed.join("latest.json"), sign(&self.key, &m)).unwrap();
        m
    }
    fn install(&self) -> Result<()> {
        self.site
            .install(&self.temp.path().join("launcher"), Some(&self.feed))
    }

    fn apply(&self, build: u64) -> Result<Update> {
        self.write_release(build, build);
        update(&self.site, &self.site.current()?, Some(&self.feed))
    }
}

#[cfg(unix)]
fn fixture_program(_dir: &Path) -> Vec<u8> {
    // Check the smoke process has no inherited user or gateway environment.
    b"#!/bin/sh\n[ \"$1\" = --jarvis-distribution-probe ] && [ -z \"$HOME\" ] && /bin/cat README.md\n".to_vec()
}

#[cfg(windows)]
fn fixture_program(dir: &Path) -> Vec<u8> {
    use std::process::Command;
    let program = dir.join("fixture.exe");
    if !program.exists() {
        let source = dir.join("fixture.rs");
        fs::write(
            &source,
            r#"fn main(){
            assert_eq!(std::env::args().nth(1).unwrap(),"--jarvis-distribution-probe");
            assert!(std::env::var_os("USERPROFILE").is_none());
            print!("{}",std::fs::read_to_string("README.md").unwrap());
        }"#,
        )
        .unwrap();
        assert!(
            Command::new("rustc")
                .arg(&source)
                .arg("-o")
                .arg(&program)
                .status()
                .unwrap()
                .success()
        );
    }
    fs::read(program).unwrap()
}

#[test]
fn rejects_untrusted_manifests_sources_and_invalid_coordinates() {
    let f = Fixture::new();
    let m = f.write_release(1, 1);
    let signed = sign(&f.key, &m);
    assert!(f.site.origin.verify(&signed).is_ok());
    assert!(f.site.origin.verify(&sign(&key(), &m)).is_err());
    assert!(
        Manifest::verify(
            &signed,
            &f.site.origin.key,
            "https://example.invalid/another"
        )
        .is_err()
    );
    let mut altered: Envelope = serde_json::from_slice(&signed).unwrap();
    altered.signed.push(' ');
    assert!(
        f.site
            .origin
            .verify(&serde_json::to_vec(&altered).unwrap())
            .is_err()
    );
    for source in [
        "http://example.invalid",
        "https://user@example.invalid",
        "https://example.invalid/..",
        "https://example.invalid?q=x",
        "https://example.invalid/#hash",
        "https://example.invalid:0",
        "https://example.invalid/'",
    ] {
        assert!(bundle::check_source(source).is_err(), "{source}");
    }
    for version in ["1.2", "1.2.3.4", "01.2.3", "-1.0.0", "1.2.3-rc", "1.2.3/.."] {
        let mut bad = m.clone();
        bad.version = version.into();
        assert!(f.site.origin.verify(&sign(&f.key, &bad)).is_err());
    }
    let mut bad = m.clone();
    bad.artifacts.push(m.artifacts[0].clone());
    assert!(f.site.origin.verify(&sign(&f.key, &bad)).is_err());
    let mut bad = m.clone();
    bad.artifacts[0].target = TARGETS[1].into();
    assert!(f.site.origin.verify(&sign(&f.key, &bad)).is_err());
    let mut bad = m;
    bad.artifacts[0].sha256 = "../bad".into();
    assert!(f.site.origin.verify(&sign(&f.key, &bad)).is_err());
}

#[test]
fn rejects_links_extra_gzip_data_and_truncation() {
    let good = pack(b"client", "doc", tar::EntryType::Regular);
    let mut extra = good.clone();
    extra.extend_from_slice(&good);
    let mut truncated = good.clone();
    truncated.pop();
    let mut broken = good;
    let end = broken.len() - 8;
    broken[end] ^= 1;
    for bytes in [
        pack(b"client", "doc", tar::EntryType::Symlink),
        pack(b"client", "doc", tar::EntryType::Link),
        extra,
        truncated,
        broken,
    ] {
        let dir = tempfile::tempdir().unwrap();
        assert!(bundle::unpack(&bytes[..], TARGET, dir.path()).is_err());
    }
}

#[test]
fn interrupted_and_stale_updates_preserve_the_running_and_selected_releases() {
    let f = Fixture::new();
    let s = &f.site;
    f.write_release(1, 1);
    f.install().unwrap();
    let first = s.current().unwrap();
    let (old, lease) = s.pin().unwrap();
    let (also_old, second) = s.pin().unwrap();
    assert_eq!(old, also_old);
    assert!(s.uninstall().is_err());
    assert!(s.rollback().is_err());
    assert!(s.running().is_err());
    let partial = s.root.join(".stage-0123456789abcdef");
    fs::create_dir(&partial).unwrap();
    fs::write(partial.join("lease"), []).unwrap();
    fs::write(partial.join("managed"), b"jarvis-distribution-v1").unwrap();
    fs::write(partial.join("partial"), b"incomplete").unwrap();
    assert_eq!(s.pin().unwrap().0, old);
    f.write_release(2, 9);
    assert!(update(s, &first, Some(&f.feed)).is_err());
    assert_eq!(s.current().unwrap(), first);
    let m = f.write_release(2, 2);
    let archive = f.feed.join(m.artifacts[0].archive_path());
    let mut broken = fs::read(&archive).unwrap();
    broken[0] ^= 1;
    fs::write(&archive, broken).unwrap();
    assert!(update(s, &first, Some(&f.feed)).is_err());
    assert_eq!(s.pin().unwrap().0, old);

    // Force a stop after a complete validated directory but before commit.
    let busy = files::lock(&s.root.join("selection.lock"), true).unwrap();
    assert!(f.apply(2).is_err());
    assert!(s.program(&m.artifacts[0].sha256).exists());
    assert_eq!(s.current().unwrap(), first);
    drop(busy);
    f.apply(2).unwrap();
    assert!(!partial.exists());
    let newer = s.current().unwrap();
    assert_ne!(newer.active, first.active);
    assert_eq!(
        s.rollback().unwrap(),
        "Restored Jarvis 0.10.0 (build 1) for the next launch."
    );
    f.apply(2).unwrap();
    assert_eq!(s.current().unwrap().active, first.active);
    f.write_release(3, 3);
    assert!(update(s, &newer, Some(&f.feed)).is_err());
    f.apply(3).unwrap();
    f.apply(4).unwrap();
    assert!(old.is_file());
    drop(lease);
    f.apply(5).unwrap();
    assert!(old.is_file());
    drop(second);
    f.apply(6).unwrap();
    assert!(!old.exists());
    assert_eq!(fs::read(s.launcher()).unwrap(), LAUNCHER);
    let current = s.current().unwrap();
    fs::write(s.program(&current.active), b"wrong").unwrap();
    assert!(s.pin().is_err());
    s.rollback().unwrap();
    assert!(s.pin().is_ok());
    assert!(s.rollback().is_err());
}

#[test]
fn side_by_side_migration_and_removal_preserve_login_and_unmanaged_files() {
    let f = Fixture::new();
    let s = &f.site;
    let profile = f.temp.path().join("jarvis");
    fs::create_dir(&profile).unwrap();
    let login = profile.join("tester-auth.json");
    fs::write(&login, b"fixture").unwrap();
    let python = f.temp.path().join("uv");
    fs::create_dir(&python).unwrap();
    fs::write(python.join("jarvis"), b"python").unwrap();
    f.write_release(1, 1);
    f.install().unwrap();
    f.install().unwrap();
    let alias = s.launcher().with_file_name(if cfg!(windows) {
        "jarvis.exe"
    } else {
        "jarvis"
    });
    assert!(!alias.exists());
    fs::write(&alias, b"other").unwrap();
    assert!(s.migrate().is_err());
    assert_eq!(fs::read(&alias).unwrap(), b"other");
    fs::remove_file(&alias).unwrap();
    s.migrate().unwrap();
    s.migrate().unwrap();
    assert_eq!(fs::read(&alias).unwrap(), LAUNCHER);
    let unrelated = s.root.join(format!("r-{}", "a".repeat(64)));
    fs::create_dir(&unrelated).unwrap();
    fs::write(unrelated.join("keep"), b"other").unwrap();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            s.launcher().metadata().unwrap().permissions().mode() & 0o777,
            0o700
        );
        s.add_path().unwrap();
        s.add_path().unwrap();
        let relative = fs::read_to_string(s.root.join("path")).unwrap();
        let path = f.temp.path().join(relative);
        let original = fs::read_to_string(&path).unwrap();
        assert_eq!(original.matches("# Jarvis native CLI").count(), 1);
        fs::write(&path, format!("before\n{original}after\n")).unwrap();
        s.uninstall().unwrap();
        assert_eq!(fs::read_to_string(path).unwrap(), "before\nafter\n");
    }
    #[cfg(windows)]
    s.uninstall().unwrap();
    assert!(!alias.exists());
    assert!(!s.launcher().exists());
    assert!(unrelated.join("keep").exists());
    assert_eq!(fs::read(&login).unwrap(), b"fixture");
    assert_eq!(fs::read(python.join("jarvis")).unwrap(), b"python");
}

#[cfg(unix)]
#[test]
fn linked_installation_is_refused() {
    let f = Fixture::new();
    std::os::unix::fs::symlink(&f.feed, &f.site.root).unwrap();
    assert!(f.install().is_err());
    assert!(!f.feed.join("bin").exists());
}

#[test]
fn failed_first_probe_does_not_publish_a_dead_command() {
    let f = Fixture::new();
    f.write_release(1, 2);
    assert!(f.install().is_err());
    assert!(!f.site.launcher().exists());
    assert!(!f.site.root.join("current").exists());
    f.write_release(2, 2);
    f.install().unwrap();
    assert!(f.site.pin().is_ok());
}

#[test]
fn cleanup_leaves_unmarked_directories_with_unrelated_locks() {
    let f = Fixture::new();
    f.write_release(1, 1);
    f.install().unwrap();
    let dir = f.site.root.join(format!("r-{}", "f".repeat(64)));
    fs::create_dir(&dir).unwrap();
    fs::write(dir.join("lease"), b"unknown").unwrap();
    f.apply(2).unwrap();
    assert!(dir.join("lease").exists());
    f.site.uninstall().unwrap();
    assert!(dir.join("lease").exists());
}

#[test]
fn exit_updates_apply_only_a_finished_download_from_the_same_session() {
    use std::sync::mpsc;
    use std::time::{Duration, Instant};
    let f = Fixture::new();
    f.write_release(1, 1);
    f.install().unwrap();
    let caller = f.site.current().unwrap();
    f.write_release(2, 2);
    let make_pending = || {
        let site = f.site.clone();
        let worker_site = site.clone();
        let feed = f.feed.clone();
        let high = caller.high;
        let worker = thread::spawn(move || {
            worker_site
                .origin
                .download(&worker_site.root, Some(&feed), Some(high))
        });
        let deadline = Instant::now() + Duration::from_secs(10);
        while !worker.is_finished() {
            assert!(Instant::now() < deadline);
            thread::sleep(Duration::from_millis(1));
        }
        PendingUpdate {
            site,
            caller: caller.clone(),
            worker,
        }
    };
    let (tx, rx) = mpsc::channel();
    let unfinished = PendingUpdate {
        site: f.site.clone(),
        caller: caller.clone(),
        worker: thread::spawn(move || {
            rx.recv_timeout(Duration::from_secs(5))?;
            Ok(None)
        }),
    };
    assert!(unfinished.finish().unwrap().is_none());
    tx.send(()).unwrap();
    let ready = make_pending();
    let stale = make_pending();
    assert_eq!(f.site.current().unwrap(), caller);
    assert!(ready.finish().unwrap().is_some());
    assert!(stale.finish().is_err());
    assert_eq!(f.site.current().unwrap().high, ([0, 10, 0], 2));
}

/// A program being started shares every open file for an instant, and so its locks.
#[test]
fn a_lock_freed_a_moment_later_is_not_another_jarvis() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("update.lock");
    let held = files::lock(&path, false).unwrap();
    std::thread::scope(|scope| {
        scope.spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(15));
            drop(held);
        });
        files::lock(&path, false).unwrap();
    });
    let _held = files::lock(&path, false).unwrap();
    assert!(files::lock(&path, true).is_err());
}
