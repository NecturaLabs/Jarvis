//! The sole transferable check. It has no shell, host network or writable
//! project, including while it is still a foreground command.
use crate::{
    Dir, Local, digest,
    files::SKIP,
    layout::{self, Place},
    process::Stage,
    trust,
};
use serde_json::Value;
use std::{
    collections::BTreeMap,
    fs, io,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::atomic::{AtomicBool, Ordering},
    time::{Duration, Instant},
};

pub trait Supervisor: Send + Sync {
    /// None means isolation was unavailable before dispatch. Never rerun
    /// after a process was started, even if it returned no usable output.
    fn run(&self, check: Check, cancel: &AtomicBool) -> Option<Value>;
}

pub struct Check {
    root: PathBuf,
    state: PathBuf,
    audit_rules: crate::auditlog::Rules,
    protected: Vec<PathBuf>,
    identity: crate::storage::Identity,
    pub deadline: Instant,
    pub scratch: PathBuf,
    pub revision: String,
    discovery: bool,
}

impl Check {
    pub(crate) fn eligible(local: &Local, stages: &[Stage]) -> Option<Self> {
        let [Stage::Direct(args)] = stages else {
            return None;
        };
        let (exe, tail) = args.split_first()?;
        if !(tail == ["-m", "unittest"] || tail == ["-m", "unittest", "discover"])
            || local.editor
            || local.one_shot
            || !local.trusted()
            || local.turn.review_automatic
        {
            return None;
        }
        let path = match exe.as_str() {
            "/usr/bin/python3" => PathBuf::from(exe),
            "python3" => std::env::split_paths(&std::env::var_os("PATH")?)
                .map(|d| d.join("python3"))
                .find(|p| p.exists())?,
            _ => return None,
        };
        if !path.is_absolute()
            || path.canonicalize().ok()? != Path::new("/usr/bin/python3").canonicalize().ok()?
        {
            return None;
        }
        Some(Self {
            root: local.root.clone(),
            state: local.state.clone(),
            identity: local.identity,
            audit_rules: local.audit_rules,
            protected: local.protected.clone(),
            deadline: Instant::now() + local.timeout,
            scratch: local.scratch_dir()?.to_owned(),
            revision: String::new(),
            discovery: tail.len() == 3,
        })
    }
    pub fn record(&self, receipt: &Value) -> io::Result<()> {
        crate::auditlog::AuditLog {
            state: &self.state,
            rules: self.audit_rules,
        }
        .record_action(receipt)
    }

    pub fn authorized(&self) -> bool {
        trust::is_trusted(&self.root, &self.state)
            && Dir::open(&self.root, false)
                .and_then(|d| d.identity())
                .is_ok_and(|v| v == self.identity)
    }

    // Never follow links or copy a partial project. The snapshot is deliberately
    // small. Larger workspaces and unsupported entries stay in the foreground.
    fn capture(&self, target: Option<&Path>, cancel: &AtomicBool) -> Option<String> {
        if !self.authorized() {
            return None;
        }
        let mut remaining = 8 * 1024 * 1024;
        let mut files = BTreeMap::new();
        let mut dirs = vec![PathBuf::new()];
        let end = Instant::now() + Duration::from_millis(750);
        while let Some(relative) = dirs.pop() {
            let dir = Dir::open(&self.root.join(&relative), false).ok()?;
            let mut names = vec![];
            let mut complete = true;
            dir.visit(|name| {
                if let Some(name) = name
                    && trust::valid_name(name)
                    && names.len() + files.len() + dirs.len() < 1024
                {
                    names.push(name.to_owned());
                    true
                } else {
                    complete = false;
                    false
                }
            })
            .ok()?;
            if !complete {
                return None;
            }
            for name in names {
                if cancel.load(Ordering::Acquire) || Instant::now() >= end {
                    return None;
                }
                let rel = relative.join(&name);
                let path = self.root.join(&rel);
                if trust::reserved(&path)
                    || self.protected.iter().any(|d| trust::under(&path, d))
                    || SKIP.contains(&name.as_str())
                {
                    return None;
                }
                let info = dir.metadata(&name).ok()?;
                if info.dir {
                    if let Some(dest) = target {
                        fs::create_dir(dest.join(&rel)).ok()?;
                    }
                    dirs.push(rel.clone());
                } else {
                    let (bytes, read) = dir.read(&name, remaining).ok()?;
                    if info != read {
                        return None;
                    }
                    remaining = remaining.checked_sub(bytes.len())?;
                    if let Some(dest) = target {
                        fs::write(dest.join(&rel), bytes).ok()?;
                    }
                }
                files.insert(rel, info.revision);
            }
        }
        Some(digest(serde_json::to_vec(&files).ok()?))
    }

    /// The start of a check of the project in `root`, with the libraries where `system` has them.
    fn sandbox(system: &Path, root: &Path) -> Command {
        let places = layout::places(system, &["/lib", "/lib64"], &["/usr/lib"]);
        let mut command = Command::new("/usr/bin/prlimit");
        command
            .env_clear()
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .args([
                "--as=536870912",
                "--cpu=30",
                "--nofile=96",
                "--fsize=16777216",
                "--",
                "/usr/bin/bwrap",
                "--unshare-all",
                "--unshare-user",
                "--disable-userns",
                "--die-with-parent",
                "--new-session",
                "--cap-drop",
                "ALL",
                "--clearenv",
                "--ro-bind",
                "/usr/lib",
                "/usr/lib",
            ])
            .args(places.iter().flat_map(Place::options))
            .args([
                "--ro-bind",
                "/usr/bin/prlimit",
                "/usr/bin/prlimit",
                "--ro-bind",
                "/usr/bin/python3",
                "/usr/bin/python3",
                "--ro-bind",
            ])
            .arg(root)
            .args([
                "/project",
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--size",
                "33554432",
                "--tmpfs",
                "/tmp",
                "--remount-ro",
                "/",
                "--setenv",
                "HOME",
                "/tmp",
                "--setenv",
                "TMPDIR",
                "/tmp",
                "--setenv",
                "PATH",
                "/usr/bin",
                "--chdir",
                "/project",
                "--",
                "/usr/bin/prlimit",
                "--nproc=32",
                "--",
                "/usr/bin/python3",
                "-B",
            ]);
        command
    }
    pub fn prepare(&mut self, target: &Path, cancel: &AtomicBool) -> Option<Command> {
        if target.starts_with(&self.root)
            || !Self::sandbox(Path::new("/"), target)
                .args(["-I", "-S", "-c", "pass"])
                .status()
                .ok()?
                .success()
        {
            return None;
        }
        self.revision = self.capture(Some(target), cancel)?;
        let mut cmd = Self::sandbox(Path::new("/"), target);
        cmd.args(["-m", "unittest"]);
        if self.discovery {
            cmd.arg("discover");
        }
        Some(cmd)
    }
    pub fn unchanged(&self) -> bool {
        self.capture(None, &AtomicBool::new(false))
            .is_some_and(|key| key == self.revision)
    }
    pub fn monitor(
        &self,
        child: &mut std::process::Child,
        cancel: &AtomicBool,
        active: impl Fn() -> bool,
    ) -> io::Result<Value> {
        crate::process::isolated_exit(child, self.deadline, cancel, || {
            self.authorized() && active()
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;

    /// The options for the libraries, on a system whose /lib64 leads there.
    fn libraries(lib64: &str) -> Vec<String> {
        let system = tempfile::tempdir().unwrap();
        let at = |name: &str| system.path().join(name);
        fs::create_dir_all(at("usr/lib")).unwrap();
        fs::create_dir_all(at("usr/lib64")).unwrap();
        symlink("usr/lib", at("lib")).unwrap();
        symlink(lib64, at("lib64")).unwrap();
        let command = Check::sandbox(system.path(), Path::new("/made/project"));
        let args = command
            .get_args()
            .map(|arg| arg.to_str().unwrap().to_owned());
        let args = args.skip_while(|arg| arg != "--clearenv").skip(1);
        args.take_while(|arg| arg != "/usr/bin/prlimit").collect()
    }

    #[test]
    fn a_check_finds_its_libraries_where_the_system_has_them() {
        let of = |more: &str| {
            let all =
                format!("--ro-bind /usr/lib /usr/lib --symlink usr/lib /lib {more} --ro-bind");
            all.split(' ').map(str::to_owned).collect::<Vec<_>>()
        };
        assert_eq!(libraries("usr/lib"), of("--symlink usr/lib /lib64"));
        let own = "--symlink usr/lib64 /lib64 --ro-bind /usr/lib64 /usr/lib64";
        assert_eq!(libraries("usr/lib64"), of(own));
    }
}
