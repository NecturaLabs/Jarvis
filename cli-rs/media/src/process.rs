use std::env;
use std::fs::{self, File};
use std::io::{self, Read, Seek};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

pub fn installed(name: &str, root: &Path) -> Option<PathBuf> {
    let name = format!("{name}{}", env::consts::EXE_SUFFIX);
    let paths = env::var_os("PATH")?;
    let binary = env::split_paths(&paths)
        .filter(|dir| dir.is_absolute())
        .map(|dir| dir.join(&name))
        .find(|path| executable(path))?;
    external(&binary, root)
}

pub fn external(path: &Path, root: &Path) -> Option<PathBuf> {
    let root = root.canonicalize().ok()?;
    let real = path.canonicalize().ok()?;
    if !path.is_absolute()
        || path.starts_with(&root)
        || real.starts_with(root)
        || !executable(&real)
    {
        return None;
    }
    Some(real)
}

fn executable(path: &Path) -> bool {
    let Ok(meta) = fs::metadata(path) else {
        return false;
    };
    #[cfg(unix)]
    if rustix::fs::access(path, rustix::fs::Access::EXEC_OK).is_err() {
        return false;
    }
    meta.is_file()
}

pub fn private(binary: &Path, cwd: &Path) -> Command {
    let mut command = Command::new(binary);
    command.env_clear().current_dir(cwd).stderr(Stdio::null());
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
        if let Some(system) = env::var_os("SYSTEMROOT") {
            command.env("SYSTEMROOT", system);
        }
    }
    command
}

/// Only reap the child we started, even on cancellation or a failed handshake.
pub struct Owned(pub Child);

impl Drop for Owned {
    fn drop(&mut self) {
        self.0.stdin.take();
        if !matches!(self.0.try_wait(), Ok(Some(_))) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }
}

/// Use anonymous, seekable files. A daemon inheriting stdout can't hold up EOF.
pub fn output(
    command: &mut Command,
    source: &mut File,
    timeout: Duration,
    limit: u64,
) -> io::Result<Vec<u8>> {
    source.rewind()?;
    let mut sink = tempfile::tempfile()?;
    let mut child = Owned(
        command
            .stdin(source.try_clone()?)
            .stdout(sink.try_clone()?)
            .stderr(Stdio::null())
            .spawn()?,
    );
    let deadline = Instant::now() + timeout;
    loop {
        if sink.metadata()?.len() > limit || Instant::now() >= deadline {
            return Err(io::ErrorKind::InvalidData.into());
        }
        if let Some(status) = child.0.try_wait()? {
            if !status.success() {
                return Err(io::ErrorKind::InvalidData.into());
            }
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    sink.rewind()?;
    let mut data = Vec::new();
    sink.take(limit + 1).read_to_end(&mut data)?;
    if data.len() as u64 > limit {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(data)
}
