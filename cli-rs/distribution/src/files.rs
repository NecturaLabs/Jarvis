use anyhow::{Context, Result, ensure};
use std::{
    fs::{self, File},
    io::{self, Read, Write},
    path::Path,
};

pub(crate) fn check(path: &Path, directory: bool) -> Result<()> {
    let metadata = path.symlink_metadata()?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        ensure!(
            metadata.file_attributes() & 0x400 == 0,
            "refusing a reparse point"
        );
    }
    ensure!(
        if directory {
            metadata.is_dir()
        } else {
            metadata.is_file()
        },
        "unexpected linked or special installation path"
    );
    Ok(())
}

pub(crate) fn private_directory(path: &Path) -> Result<()> {
    let builder = fs::DirBuilder::new();
    #[cfg(unix)]
    let builder = {
        let mut builder = builder;
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
        builder
    };
    match builder.create(path) {
        Ok(()) => (),
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
        Err(e) => return Err(e.into()),
    }
    check(path, true)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        ensure!(
            path.metadata()?.mode() & 0o077 == 0,
            "installation directory is not private"
        );
    }
    Ok(())
}

pub(crate) fn read(path: &Path, limit: u64) -> Result<Vec<u8>> {
    check(path, false)?;
    let mut bytes = vec![];
    File::open(path)?.take(limit + 1).read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= limit, "local file exceeds size limit");
    Ok(bytes)
}

pub(crate) fn lock(path: &Path, shared: bool) -> Result<File> {
    if path.symlink_metadata().is_ok() {
        check(path, false)?;
    }
    let f = File::options()
        .read(true)
        .write(true)
        .create(!shared)
        .open(path)?;
    // A program being started shares every open file until it runs, so a lock just released can
    // look held for an instant.
    let until = std::time::Instant::now() + std::time::Duration::from_millis(500);
    loop {
        let result = if shared {
            f.try_lock_shared()
        } else {
            f.try_lock()
        };
        match result {
            Err(std::fs::TryLockError::WouldBlock) if std::time::Instant::now() < until => {
                std::thread::sleep(std::time::Duration::from_millis(3));
            }
            result => {
                result.context("another Jarvis process is using this installation")?;
                return Ok(f);
            }
        }
    }
}

pub(crate) fn atomic(path: &Path, bytes: &[u8], replace: bool) -> Result<()> {
    let mut file = tempfile::NamedTempFile::new_in(path.parent().unwrap())?;
    file.write_all(bytes)?;
    if replace && path.symlink_metadata().is_ok() {
        check(path, false)?;
        file.as_file()
            .set_permissions(path.metadata()?.permissions())?;
    }
    file.as_file().sync_all()?;
    if replace {
        file.persist(path)?;
    } else {
        file.persist_noclobber(path)?;
    }
    Ok(())
}

pub(crate) fn copy_launcher(source: &Path, dest: &Path) -> Result<()> {
    let mut temp = tempfile::NamedTempFile::new_in(dest.parent().unwrap())?;
    io::copy(&mut File::open(source)?, &mut temp)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        temp.as_file()
            .set_permissions(fs::Permissions::from_mode(0o700))?;
    }
    temp.as_file().sync_all()?;
    temp.persist_noclobber(dest)?;
    Ok(())
}
