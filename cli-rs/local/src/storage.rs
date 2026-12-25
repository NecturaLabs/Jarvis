//! Handle-relative filesystem operations shared by edits and private state.
use crate::{digest, random_id};
use std::fs::File;
use std::io::{self, BufWriter, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

#[cfg(unix)]
use rustix::fs::{self as at, AtFlags, Mode, OFlags};
#[cfg(windows)]
use std::{
    fs::OpenOptions,
    os::windows::{fs::OpenOptionsExt, io::AsRawHandle},
};
#[cfg(windows)]
use windows_sys::Win32::Storage::FileSystem::*;

// A concurrent fork may hold another descriptor until exec. End the
// critical section here even if that descriptor outlives this handle.
pub(crate) struct Lease(pub File);
impl Drop for Lease {
    fn drop(&mut self) {
        let _ = self.0.unlock();
    }
}

pub type Identity = (u64, u64);

#[derive(Clone, Debug, PartialEq)]
pub struct Info {
    pub id: Identity,
    pub revision: String,
    pub mode: u32,
    pub size: u64,
    pub modified: f64,
    pub dir: bool,
    pub regular: bool,
    pub link: bool,
    /// It has no second name. An open file that was deleted meanwhile has none at all.
    pub single: bool,
}

#[cfg(unix)]
fn info(s: at::Stat) -> Info {
    fn wide(n: impl Into<i128>) -> u64 {
        n.into() as u64
    }
    let kind = at::FileType::from_raw_mode(s.st_mode);
    let mtime = i128::from(s.st_mtime) * 1_000_000_000 + i128::from(s.st_mtime_nsec);
    let ctime = i128::from(s.st_ctime) * 1_000_000_000 + i128::from(s.st_ctime_nsec);
    Info {
        id: (wide(s.st_dev), wide(s.st_ino)),
        revision: digest(format!(
            "({}, {}, {}, {}, {mtime}, {ctime})",
            s.st_dev, s.st_ino, s.st_mode, s.st_size
        )),
        mode: wide(s.st_mode) as u32 & 0o777,
        size: s.st_size.max(0) as u64,
        modified: mtime as f64 / 1e9,
        dir: kind == at::FileType::Directory,
        regular: kind == at::FileType::RegularFile,
        link: kind == at::FileType::Symlink,
        single: s.st_nlink <= 1,
    }
}

#[cfg(unix)]
pub fn inspect(file: &File) -> io::Result<Info> {
    Ok(info(at::fstat(file)?))
}

#[cfg(windows)]
pub fn inspect(file: &File) -> io::Result<Info> {
    let mut s = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: file owns the live handle and s is writable for the entire call.
    if unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut s) } == 0 {
        return Err(io::Error::last_os_error());
    }
    if s.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT != 0 {
        return Err(invalid());
    }
    let meta = file.metadata()?;
    let id = (
        s.dwVolumeSerialNumber as u64,
        ((s.nFileIndexHigh as u64) << 32) | s.nFileIndexLow as u64,
    );
    let stamp = meta
        .modified()?
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default();
    Ok(Info {
        id,
        revision: digest(format!(
            "{id:?}:{}:{}:{stamp:?}",
            s.dwFileAttributes,
            meta.len()
        )),
        mode: if meta.permissions().readonly() {
            0o400
        } else {
            0o600
        },
        size: meta.len(),
        modified: stamp.as_secs_f64(),
        dir: meta.is_dir(),
        link: false,
        regular: meta.is_file(),
        single: s.nNumberOfLinks <= 1,
    })
}

pub fn invalid() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "Unsafe file or directory.")
}
pub fn absent<T>(value: io::Result<T>) -> io::Result<Option<T>> {
    match value {
        Ok(v) => Ok(Some(v)),
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}

/// What a folder says a name in it is.
#[derive(Clone, Copy, PartialEq)]
pub(crate) enum Kind {
    Folder,
    File,
    /// A link, a device and the like.
    Other,
    /// Some file systems do not tell.
    Unknown,
}

pub struct Dir {
    file: File,
    #[cfg(windows)]
    path: PathBuf,
    #[cfg(windows)]
    _parents: Vec<File>,
}

#[cfg(windows)]
fn windows_open(path: &Path, dir: bool) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options
        .read(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS);
    // Keep opened ancestors in place even on systems with directory junctions.
    if dir {
        options.share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE);
    }
    let file = options.open(path)?;
    let i = inspect(&file)?;
    if dir && !i.dir {
        return Err(invalid());
    }
    Ok(file)
}

/// On macOS, `/var`, `/tmp`, and `/etc` are SIP-protected root links to `/private/*`.
/// Resolve only those system-owned root prefixes so component-by-component `O_NOFOLLOW`
/// still rejects every user-writable symlink underneath.
#[cfg(target_os = "macos")]
fn system_root(path: &Path) -> PathBuf {
    for link in ["/var", "/tmp", "/etc"] {
        if let Ok(rest) = path.strip_prefix(link) {
            return Path::new("/private")
                .join(link.trim_start_matches('/'))
                .join(rest);
        }
    }
    path.to_path_buf()
}

impl Dir {
    pub fn open(path: &Path, create: bool) -> io::Result<Self> {
        if !path.is_absolute() {
            return Err(invalid());
        }
        #[cfg(target_os = "macos")]
        let resolved = system_root(path);
        #[cfg(target_os = "macos")]
        let path = resolved.as_path();
        let mut prefix = PathBuf::new();
        let mut file = None;
        #[cfg(windows)]
        let mut parents = Vec::new();
        for part in path.components() {
            prefix.push(part.as_os_str());
            match part {
                Component::Prefix(_) => continue,
                Component::RootDir => {
                    #[cfg(unix)]
                    {
                        file = Some(File::open(&prefix)?);
                    }
                    #[cfg(windows)]
                    {
                        file = Some(windows_open(&prefix, true)?);
                    }
                }
                Component::Normal(_name) => {
                    let parent = file.take().ok_or_else(invalid)?;
                    #[cfg(unix)]
                    {
                        let flags =
                            OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC | OFlags::RDONLY;
                        let open = || at::openat(&parent, _name, flags, Mode::empty());
                        let fd = match open() {
                            Err(rustix::io::Errno::NOENT) if create => {
                                match at::mkdirat(&parent, _name, Mode::from_raw_mode(0o700)) {
                                    Ok(()) | Err(rustix::io::Errno::EXIST) => {}
                                    Err(e) => return Err(e.into()),
                                }
                                open()?
                            }
                            r => r?,
                        };
                        file = Some(fd.into());
                    }
                    #[cfg(windows)]
                    {
                        if create && !prefix.try_exists()? {
                            std::fs::create_dir(&prefix)?;
                        }
                        file = Some(windows_open(&prefix, true)?);
                        parents.push(parent);
                    }
                }
                _ => return Err(invalid()),
            }
        }
        Ok(Self {
            file: file.ok_or_else(invalid)?,
            #[cfg(windows)]
            path: prefix,
            #[cfg(windows)]
            _parents: parents,
        })
    }

    /// Verify that the open directory handle is owned by the current user.
    pub fn owned_by_user(&self) -> io::Result<bool> {
        #[cfg(unix)]
        {
            Ok(at::fstat(&self.file)?.st_uid == rustix::process::geteuid().as_raw())
        }
        #[cfg(not(unix))]
        {
            Ok(true)
        }
    }

    /// Restrict a private profile directory through the already checked handle.
    pub fn restrict(&self) -> io::Result<()> {
        #[cfg(unix)]
        at::fchmod(&self.file, Mode::from_raw_mode(0o700))?;
        Ok(())
    }

    pub fn identity(&self) -> io::Result<Identity> {
        Ok(inspect(&self.file)?.id)
    }

    /// The identity that lasts: the number of a device may be another one after a restart, or each
    /// time a disk image is mounted. A filesystem without a name of its own gives 0.
    pub fn lasting_identity(&self) -> io::Result<Identity> {
        #[cfg(target_os = "linux")]
        {
            Ok((at::fstatvfs(&self.file)?.f_fsid, self.identity()?.1))
        }
        #[cfg(not(target_os = "linux"))]
        {
            self.identity()
        }
    }

    pub fn metadata(&self, name: &str) -> io::Result<Info> {
        #[cfg(unix)]
        {
            Ok(info(at::statat(
                &self.file,
                name,
                AtFlags::SYMLINK_NOFOLLOW,
            )?))
        }
        #[cfg(windows)]
        {
            inspect(&windows_open(&self.path.join(name), false)?)
        }
    }

    pub fn visit(&self, mut visit: impl FnMut(Option<&str>) -> bool) -> io::Result<()> {
        self.visit_kinds(|name, _| visit(name))
    }

    /// Like `visit`, with what the folder itself says each name is. That costs nothing more, where
    /// `metadata` looks at every one of them.
    pub(crate) fn visit_kinds(
        &self,
        mut visit: impl FnMut(Option<&str>, Kind) -> bool,
    ) -> io::Result<()> {
        #[cfg(unix)]
        for entry in at::Dir::read_from(&self.file)? {
            let entry = entry?;
            let name = entry.file_name().to_str().ok();
            let kind = match entry.file_type() {
                at::FileType::Directory => Kind::Folder,
                at::FileType::RegularFile => Kind::File,
                at::FileType::Unknown => Kind::Unknown,
                _ => Kind::Other,
            };
            if !matches!(name, Some("." | "..")) && !visit(name, kind) {
                break;
            }
        }
        #[cfg(windows)]
        for entry in std::fs::read_dir(&self.path)? {
            let entry = entry?;
            let kind = entry.file_type().map_or(Kind::Unknown, |kind| {
                if kind.is_symlink() {
                    Kind::Other
                } else if kind.is_dir() {
                    Kind::Folder
                } else {
                    Kind::File
                }
            });
            if !visit(entry.file_name().to_str(), kind) {
                break;
            }
        }
        Ok(())
    }

    /// Open a file to read it, never through a link.
    fn reading(&self, name: &str) -> io::Result<File> {
        #[cfg(unix)]
        {
            let flags = OFlags::NOFOLLOW | OFlags::CLOEXEC | OFlags::NONBLOCK | OFlags::RDONLY;
            Ok(at::openat(&self.file, name, flags, Mode::empty())?.into())
        }
        #[cfg(windows)]
        {
            windows_open(&self.path.join(name), false)
        }
    }

    /// A regular file with one name, open to read it.
    pub(crate) fn regular(&self, name: &str) -> io::Result<File> {
        let file = self.reading(name)?;
        let info = inspect(&file)?;
        if !info.regular || !info.single {
            return Err(invalid());
        }
        Ok(file)
    }

    /// The first bytes of a file that others may be writing to.
    pub(crate) fn head(&self, name: &str, most: usize) -> io::Result<Vec<u8>> {
        let mut data = Vec::new();
        self.regular(name)?
            .take(most as u64)
            .read_to_end(&mut data)?;
        Ok(data)
    }

    /// Give a file another name in this folder, in place of what has it.
    pub(crate) fn rename(&self, from: &str, to: &str) -> io::Result<()> {
        #[cfg(unix)]
        {
            Ok(at::renameat(&self.file, from, &self.file, to)?)
        }
        #[cfg(windows)]
        {
            std::fs::rename(self.path.join(from), self.path.join(to))
        }
    }

    pub fn read(&self, name: &str, limit: usize) -> io::Result<(Vec<u8>, Info)> {
        let before = self.metadata(name)?;
        if !before.regular || !before.single || before.size > limit as u64 {
            return Err(invalid());
        }
        let file = self.reading(name)?;
        if inspect(&file)? != before {
            return Err(invalid());
        }
        let mut data = Vec::new();
        (&file).take(limit as u64 + 1).read_to_end(&mut data)?;
        if data.len() as u64 != before.size
            || inspect(&file)? != before
            || self.metadata(name)? != before
        {
            return Err(invalid());
        }
        Ok((data, before))
    }

    pub(crate) fn lease(&self, name: &str) -> io::Result<Lease> {
        self.lock_file(name).map(Lease)
    }

    /// Open and lock a private file, made when there is none. `WouldBlock` when someone else holds
    /// it for longer than an instant.
    pub fn lock_file(&self, name: &str) -> io::Result<File> {
        self.lock_until(name, Instant::now() + Duration::from_millis(500))
    }

    pub(crate) fn lock_until(&self, name: &str, until: Instant) -> io::Result<File> {
        #[cfg(unix)]
        let file: File = {
            let flags = OFlags::NOFOLLOW
                | OFlags::NONBLOCK
                | OFlags::CLOEXEC
                | OFlags::APPEND
                | OFlags::RDWR;
            // On Darwin, concurrent openat(O_CREAT) calls on a new name can
            // return ENOENT. Elect one creator and open its file for peers.
            match at::openat(
                &self.file,
                name,
                flags | OFlags::CREATE | OFlags::EXCL,
                Mode::from_raw_mode(0o600),
            ) {
                Err(rustix::io::Errno::EXIST) => {
                    at::openat(&self.file, name, flags, Mode::empty())?
                }
                result => result?,
            }
            .into()
        };
        #[cfg(windows)]
        let file = OpenOptions::new()
            .read(true)
            .append(true)
            .create(true)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
            .open(self.path.join(name))?;
        let meta = inspect(&file)?;
        if !meta.regular || !meta.single {
            return Err(invalid());
        }
        claim_until(&file, until)?;
        #[cfg(unix)]
        if meta.mode != 0o600 {
            at::fchmod(&file, Mode::from_raw_mode(0o600))?;
        }
        Ok(file)
    }

    pub fn remove(&self, name: &str) -> io::Result<()> {
        #[cfg(unix)]
        {
            Ok(at::unlinkat(&self.file, name, AtFlags::empty())?)
        }
        #[cfg(windows)]
        {
            std::fs::remove_file(self.path.join(name))
        }
    }

    /// A new private file that takes the place of another once it is written.
    fn staging(&self) -> io::Result<(File, Staged<'_>)> {
        let name = format!(".jarvis-{}", random_id()?);
        #[cfg(unix)]
        let file: File = at::openat(
            &self.file,
            &*name,
            OFlags::CREATE | OFlags::EXCL | OFlags::WRONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            Mode::from_raw_mode(0o600),
        )?
        .into();
        #[cfg(windows)]
        let file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(self.path.join(&name))?;
        let staged = Staged {
            dir: self,
            name,
            info: inspect(&file)?,
            published: false,
        };
        Ok((file, staged))
    }

    /// The same, holding what `write` puts in it.
    pub(crate) fn stage_by(
        &self,
        write: impl FnOnce(&mut BufWriter<&File>) -> io::Result<()>,
    ) -> io::Result<Staged<'_>> {
        let (file, mut staged) = self.staging()?;
        let mut out = BufWriter::new(&file);
        write(&mut out)?;
        out.flush()?;
        drop(out);
        file.sync_all()?;
        staged.info = inspect(&file)?;
        Ok(staged)
    }

    pub fn stage(
        &self,
        data: &[u8],
        mode: u32,
        mut check: impl FnMut() -> io::Result<()>,
    ) -> io::Result<Staged<'_>> {
        let (mut file, mut staged) = self.staging()?;
        let mut remaining = data;
        while !remaining.is_empty() {
            check()?;
            let mut end = remaining.len().min(3000);
            if end < remaining.len() {
                if let Some(pos) = remaining[..end].iter().rposition(|&b| b == b'\n') {
                    end = pos + 1;
                } else {
                    while end > 0 && remaining[end] & 0xc0 == 0x80 {
                        end -= 1;
                    }
                }
            }
            // A run of continuation bytes cannot be UTF-8 text. Binary
            // attachments need no character boundary between writes.
            if end == 0 {
                end = remaining.len().min(3000);
            }
            file.write_all(&remaining[..end])?;
            remaining = &remaining[end..];
        }
        #[cfg(unix)]
        at::fchmod(&file, Mode::from_raw_mode(mode as _))?;
        #[cfg(windows)]
        let _ = mode;
        file.sync_all()?;
        staged.info = inspect(&file)?;
        drop(file);
        let (written, meta) = self.read(&staged.name, data.len())?;
        if meta != staged.info || written != data {
            return Err(invalid());
        }
        Ok(staged)
    }

    pub fn private(&self, name: &str, data: &[u8]) -> io::Result<()> {
        if let Some(meta) = absent(self.metadata(name))?
            && (!meta.regular || !meta.single)
        {
            return Err(invalid());
        }
        self.stage(data, 0o600, || Ok(()))?.publish(name, true)?;
        self.sync()
    }

    pub fn sync(&self) -> io::Result<()> {
        #[cfg(unix)]
        self.file.sync_all()?;
        Ok(())
    }

    #[cfg(windows)]
    pub fn lock_project(&self) -> io::Result<File> {
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .share_mode(0)
            .custom_flags(FILE_FLAG_DELETE_ON_CLOSE | FILE_FLAG_OPEN_REPARSE_POINT)
            .open(self.path.join(".jarvis-write.lock"))
    }

    #[cfg(unix)]
    pub fn lock_project(&self) -> io::Result<()> {
        claim(&self.file)
    }

    /// Keep others out of this folder until it is closed, on a disk that has locks. It is the lock
    /// of `jarvis_system::alone`.
    #[cfg(unix)]
    pub fn lock_folder(&self) -> io::Result<()> {
        match claim(&self.file) {
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => Err(error),
            _ => Ok(()),
        }
    }
}

/// Lock a file, or say `WouldBlock` when someone else holds it. A command being started shares
/// every open file until it runs, so a lock just released can look held for an instant.
#[cfg(unix)]
fn claim(file: &File) -> io::Result<()> {
    claim_until(file, Instant::now() + Duration::from_millis(500))
}

fn claim_until(file: &File, until: Instant) -> io::Result<()> {
    loop {
        match file.try_lock().map_err(io::Error::from) {
            Err(e) if e.kind() == io::ErrorKind::WouldBlock && Instant::now() < until => {
                std::thread::sleep(Duration::from_millis(3));
            }
            result => return result,
        }
    }
}

pub struct Staged<'a> {
    dir: &'a Dir,
    name: String,
    info: Info,
    published: bool,
}

impl Staged<'_> {
    pub fn publish(mut self, target: &str, replace: bool) -> io::Result<()> {
        if self.dir.metadata(&self.name)? != self.info {
            return Err(invalid());
        }
        #[cfg(unix)]
        if replace {
            at::renameat(&self.dir.file, &*self.name, &self.dir.file, target)?;
        } else {
            at::linkat(
                &self.dir.file,
                &*self.name,
                &self.dir.file,
                target,
                AtFlags::empty(),
            )?;
        }
        #[cfg(windows)]
        if replace {
            std::fs::rename(self.dir.path.join(&self.name), self.dir.path.join(target))?;
        } else {
            std::fs::hard_link(self.dir.path.join(&self.name), self.dir.path.join(target))?;
        }
        self.published = replace;
        Ok(())
    }
}

impl Drop for Staged<'_> {
    fn drop(&mut self) {
        if !self.published
            && self
                .dir
                .metadata(&self.name)
                .is_ok_and(|i| i.id == self.info.id)
        {
            let _ = self.dir.remove(&self.name);
        }
    }
}

pub fn split(path: &Path) -> io::Result<(&Path, &str)> {
    Ok((
        path.parent().ok_or_else(invalid)?,
        path.file_name()
            .and_then(|s| s.to_str())
            .ok_or_else(invalid)?,
    ))
}

pub fn read(path: &Path, limit: usize) -> io::Result<(Vec<u8>, Info)> {
    let (parent, leaf) = split(path)?;
    Dir::open(parent, false)?.read(leaf, limit)
}
