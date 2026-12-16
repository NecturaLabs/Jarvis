use crate::{
    bundle::{self, Manifest, Revision, client_name, digest_name, hash_reader},
    feed::{Download, Origin},
    files::{atomic, check, copy_launcher, lock, private_directory, read},
    user_path,
};
use anyhow::{Context, Result, ensure};
use serde::{Deserialize, Serialize};
use std::{
    env,
    fs::{self, File},
    path::{Path, PathBuf},
};

const MARKER: &[u8] = b"jarvis-distribution-v1";

#[derive(Serialize, Deserialize, Clone, Debug, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Current {
    pub active: String,
    previous: Option<String>,
    // Rollback is sticky. A startup check must not reinstall the same bad build.
    pub high: Revision,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Receipt {
    launcher: String,
    channel: String,
}

#[derive(Clone)]
pub(crate) struct Install {
    pub root: PathBuf,
    pub origin: Origin,
}

impl Install {
    pub fn configured() -> Result<Self> {
        let base = if cfg!(windows) {
            env::var_os("LOCALAPPDATA")
        } else {
            env::var_os("HOME")
        }
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .context("no absolute user installation directory")?;
        let root = base.join(if cfg!(windows) {
            "Jarvis-RS"
        } else {
            ".jarvis-rs"
        });
        Ok(Self {
            root,
            origin: Origin::configured()?,
        })
    }

    pub fn launcher(&self) -> PathBuf {
        self.root.join("bin").join(client_name(self.origin.target))
    }

    fn alias(&self) -> PathBuf {
        self.launcher().with_file_name(if cfg!(windows) {
            "jarvis.exe"
        } else {
            "jarvis"
        })
    }

    fn directory(&self, id: &str) -> PathBuf {
        self.root.join(format!("r-{id}"))
    }

    pub fn program(&self, id: &str) -> PathBuf {
        self.directory(id).join(client_name(self.origin.target))
    }

    fn receipt(&self) -> Result<Receipt> {
        check(&self.root, true)?;
        let receipt: Receipt = serde_json::from_slice(&read(&self.root.join("receipt"), 4096)?)?;
        ensure!(
            receipt.channel == self.origin.identity("", 0) && digest_name(&receipt.launcher),
            "installation belongs to another distribution"
        );
        check(&self.root.join("bin"), true)?;
        Ok(receipt)
    }

    fn check_launcher(&self, path: &Path) -> Result<()> {
        let receipt = self.receipt()?;
        check(path, false)?;
        ensure!(
            hash_reader(File::open(path)?)? == receipt.launcher,
            "refusing to change a different executable"
        );
        Ok(())
    }

    pub fn current(&self) -> Result<Current> {
        self.receipt()?;
        let c: Current = serde_json::from_slice(&read(&self.root.join("current"), 4096)?)?;
        ensure!(
            digest_name(&c.active)
                && c.previous
                    .as_ref()
                    .is_none_or(|v| digest_name(v) && *v != c.active),
            "invalid native release selection"
        );
        Ok(c)
    }

    pub fn verified(&self, id: &str) -> Result<Manifest> {
        let dir = self.directory(id);
        check(&dir, true)?;
        ensure!(
            read(&dir.join("managed"), 64)? == MARKER,
            "unmanaged release"
        );
        check(&dir.join("lease"), false)?;
        let m = self
            .origin
            .verify(&read(&dir.join("release.json"), bundle::MANIFEST_LIMIT)?)?;
        let artifact = m.artifact(self.origin.target)?;
        check(&self.program(id), false)?;
        ensure!(
            artifact.sha256 == id
                && hash_reader(File::open(self.program(id))?)? == artifact.client_sha256,
            "installed native release failed verification"
        );
        Ok(m)
    }

    /// Session selection and pinning are one operation relative to pruning.
    pub fn pin(&self) -> Result<(PathBuf, File)> {
        self.receipt()?;
        let _selection = lock(&self.root.join("selection.lock"), true)?;
        let c = self.current()?;
        check(&self.directory(&c.active), true)?;
        let lease = lock(&self.directory(&c.active).join("lease"), true)?;
        drop(_selection);
        self.verified(&c.active)?;
        Ok((self.program(&c.active), lease))
    }

    pub fn running(&self) -> Result<Current> {
        let c = self.current()?;
        ensure!(
            env::current_exe()?.canonicalize()? == self.program(&c.active).canonicalize()?,
            "only the currently installed Jarvis CLI can update itself"
        );
        Ok(c)
    }

    fn writer(&self) -> Result<File> {
        check(&self.root, true)?;
        lock(&self.root.join("update.lock"), false)
    }

    pub fn install(&self, launcher: &Path, offline: Option<&Path>) -> Result<()> {
        private_directory(&self.root)?;
        let _writer = self.writer()?;
        private_directory(&self.root.join("bin"))?;
        let _selection = lock(&self.root.join("selection.lock"), false)?;
        drop(_selection);
        let path = self.root.join("receipt");
        let stable = self.launcher();
        let old = if path.try_exists()? {
            self.receipt()?;
            if stable.try_exists()? {
                self.check_launcher(&stable)?;
            }
            if self.root.join("current").try_exists()? {
                Some(self.current()?)
            } else {
                None
            }
        } else {
            ensure!(
                !stable.try_exists()? && !self.root.join("current").try_exists()?,
                "refusing to overwrite an unmanaged installation"
            );
            None
        };
        let update = self
            .origin
            .download(&self.root, offline, old.as_ref().map(|c| c.high))?;
        let install_launcher = !stable.try_exists()?;
        if install_launcher {
            let digest = hash_reader(File::open(launcher)?)?;
            if let Some(download) = &update {
                ensure!(
                    download
                        .manifest
                        .artifact(self.origin.target)?
                        .launcher_sha256
                        == digest,
                    "installer and release differ, download the current installer"
                );
            } else {
                ensure!(
                    self.receipt()?.launcher == digest,
                    "launcher does not match installation receipt"
                );
            }
            let receipt = Receipt {
                launcher: digest,
                channel: self.origin.identity("", 0),
            };
            atomic(&path, &serde_json::to_vec(&receipt)?, path.try_exists()?)?;
        }
        if let Some(download) = update {
            self.activate(old.as_ref(), download)?;
        } else {
            self.verified(&self.current()?.active)?;
        }
        if install_launcher {
            copy_launcher(launcher, &stable)?;
        }
        Ok(())
    }

    pub fn update(&self, expected: &Current, update: Download) -> Result<String> {
        let _writer = self.writer()?;
        ensure!(
            self.current()? == *expected,
            "a newer session changed the selected release"
        );
        self.activate(Some(expected), update)
    }

    // Called under the writer lock. No release is selected until every file
    // has been written, the binary has started and the checks have passed.
    fn activate(&self, old: Option<&Current>, update: Download) -> Result<String> {
        let Download {
            envelope,
            manifest,
            archive,
        } = update;
        let high = manifest.revision()?;
        ensure!(old.is_none_or(|c| high > c.high), "stale native release");
        let artifact = manifest.artifact(self.origin.target)?;
        let dir = self.directory(&artifact.sha256);
        if !dir.try_exists()? {
            let stage = tempfile::Builder::new()
                .prefix(".stage-")
                .rand_bytes(16)
                .tempdir_in(&self.root)?;
            File::create_new(stage.path().join("lease"))?;
            atomic(&stage.path().join("managed"), MARKER, false)?;
            let hash = bundle::unpack(archive, self.origin.target, stage.path())?;
            ensure!(hash == artifact.client_sha256, "unexpected client digest");
            atomic(&stage.path().join("release.json"), &envelope, false)?;
            self.origin.smoke(
                &stage.path().join(client_name(self.origin.target)),
                &manifest,
            )?;
            fs::rename(stage.path(), &dir)?;
        } else {
            // A terminated writer may have finished the release directory
            // immediately before it was about to commit the selector.
            ensure!(
                self.verified(&artifact.sha256)?.revision()? == high,
                "conflicting immutable release"
            );
            self.origin
                .smoke(&self.program(&artifact.sha256), &manifest)?;
        }
        let current = Current {
            active: artifact.sha256.clone(),
            previous: old.map(|c| c.active.clone()),
            high,
        };
        self.select(&current)?;
        Ok(format!(
            "Installed Jarvis {} (build {}) for the next launch.",
            manifest.version, manifest.build
        ))
    }

    fn select(&self, current: &Current) -> Result<()> {
        let _selection = lock(&self.root.join("selection.lock"), false)?;
        atomic(
            &self.root.join("current"),
            &serde_json::to_vec(current)?,
            true,
        )?;
        // Cleanup is best effort after the one commit point.
        if let Ok(dirs) = self.owned_dirs() {
            for dir in dirs {
                if dir == self.directory(&current.active)
                    || current
                        .previous
                        .as_ref()
                        .is_some_and(|id| dir == self.directory(id))
                {
                    continue;
                }
                if lock(&dir.join("lease"), false).is_ok() {
                    let _ = fs::remove_dir_all(&dir);
                }
            }
        }
        Ok(())
    }

    fn owned_dirs(&self) -> Result<Vec<PathBuf>> {
        let mut dirs = vec![];
        for item in fs::read_dir(&self.root)? {
            let path = item?.path();
            let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            if !(name.strip_prefix("r-").is_some_and(digest_name)
                || name
                    .strip_prefix(".stage-")
                    .is_some_and(|s| s.len() == 16 && s.bytes().all(|c| c.is_ascii_alphanumeric())))
            {
                continue;
            }
            if check(&path, true).is_ok()
                && check(&path.join("lease"), false).is_ok()
                && read(&path.join("managed"), 64).is_ok_and(|m| m == MARKER)
            {
                dirs.push(path);
            }
        }
        Ok(dirs)
    }

    pub fn rollback(&self) -> Result<String> {
        let _writer = self.writer()?;
        let mut c = self.current()?;
        let previous = c
            .previous
            .take()
            .context("no previous native release to restore")?;
        let m = self.verified(&previous)?;
        self.origin.smoke(&self.program(&previous), &m)?;
        c.previous = Some(std::mem::replace(&mut c.active, previous));
        self.select(&c)?;
        Ok(format!(
            "Restored Jarvis {} (build {}) for the next launch.",
            m.version, m.build
        ))
    }

    pub fn migrate(&self) -> Result<()> {
        let _writer = self.writer()?;
        self.check_launcher(&self.launcher())?;
        let path = self.alias();
        if self.root.join("alias").try_exists()? {
            self.check_launcher(&path)?;
        } else {
            ensure!(
                !path.try_exists()?,
                "refusing to overwrite an existing jarvis command"
            );
            copy_launcher(&self.launcher(), &path)?;
            atomic(&self.root.join("alias"), b"jarvis", false)?;
        }
        Ok(())
    }

    pub fn uninstall(&self) -> Result<()> {
        self.remove::<fn(&Path) -> Result<()>>(None)
    }

    /// Reject removal of a leased release before purging any shared profile data.
    pub fn remove<F: FnOnce(&Path) -> Result<()>>(&self, purge: Option<F>) -> Result<()> {
        let _writer = self.writer()?;
        self.check_launcher(&self.launcher())?;
        let alias = self.root.join("alias").try_exists()?;
        if alias {
            self.check_launcher(&self.alias())?;
        }
        let _selection = lock(&self.root.join("selection.lock"), false)?;
        let dirs = self.owned_dirs()?;
        let leases = dirs
            .iter()
            .map(|d| lock(&d.join("lease"), false))
            .collect::<Result<Vec<_>>>()
            .context("close other Jarvis sessions before uninstalling")?;
        if let Some(purge) = purge {
            let current = self.current()?;
            self.verified(&current.active)?;
            purge(&self.program(&current.active))?;
        }
        // The exclusive selection lock prevents new pins. Windows needs
        // every handle closed before removing the containing directory.
        drop(leases);
        if self.root.join("path").try_exists()? {
            user_path::remove(&self.root)?;
            fs::remove_file(self.root.join("path"))?;
        }
        if alias {
            user_path::remove_launcher(&self.alias())?;
            fs::remove_file(self.root.join("alias"))?;
        }
        user_path::remove_launcher(&self.launcher())?;
        if self.root.join("current").try_exists()? {
            fs::remove_file(self.root.join("current"))?;
        }
        for path in dirs {
            fs::remove_dir_all(path)?;
        }
        fs::remove_file(self.root.join("receipt"))?;
        let _ = fs::remove_dir(self.root.join("bin"));
        // Keep the two empty lock files. Removing a lock while a second
        // installer is opening it would allow two independent writers.
        Ok(())
    }

    pub fn add_path(&self) -> Result<()> {
        let _writer = self.writer()?;
        self.check_launcher(&self.launcher())?;
        user_path::add(&self.root)
    }
}
