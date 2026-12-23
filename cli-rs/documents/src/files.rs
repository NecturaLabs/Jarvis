//! Keep directory handles across approval. Re-open from the root to verify
//! identities again before publishing a newly linked, byte-checked file.
use crate::{MAX_BYTES, Over, Result, active, require, valid};
use std::{
    env,
    fs::File,
    io::{ErrorKind, Read, Seek, Write},
    path::{Component, Path, PathBuf},
};
#[cfg(unix)]
use std::{
    fs::TryLockError,
    thread,
    time::{Duration, Instant},
};

pub(super) fn relative(path: &str) -> Result<&Path> {
    require(
        valid(path, 1, 512)
            && path.trim() == path
            && !path.contains(['\\', '\r', '\t', '\n'])
            && !(cfg!(windows) && path.contains(':'))
            && !path.ends_with('/'),
    )?;
    let path = Path::new(path);
    for component in path.components() {
        let Component::Normal(part) = component else {
            return Err("relative path required".into());
        };
        let lower = part
            .to_str()
            .ok_or("path")?
            .trim_end_matches([' ', '.'])
            .to_lowercase();
        require(
            !lower.is_empty()
                && !lower.ends_with(".instructions.md")
                && !matches!(
                    lower.as_str(),
                    "agents.md"
                        | "agents.override.md"
                        | "claude.md"
                        | "claude.local.md"
                        | "gemini.md"
                        | "copilot-instructions.md"
                        | ".agent"
                        | ".agents"
                        | ".aider"
                        | ".copilot"
                        | ".roo"
                        | ".continue"
                        | ".claude"
                        | ".codex"
                        | ".gemini"
                        | ".cursor"
                        | ".cursorrules"
                        | ".windsurf"
                        | ".windsurfrules"
                        | ".aider.conf.yml"
                        | ".opencode"
                        | ".clinerules"
                        | ".jarvis"
                        | ".git"
                ),
        )?;
    }
    Ok(path)
}

fn protected(path: &Path) -> bool {
    let mut bases = Vec::new();
    for name in [
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "APPDATA",
        "LOCALAPPDATA",
    ] {
        if let Some(p) = env::var_os(name)
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
        {
            bases.push(p);
        }
    }
    if let Some(home) = env::home_dir() {
        bases.push(home.join(".config"));
        bases.push(home.join(".local").join("state"));
        bases.push(home.join("Library").join("Application Support"));
        bases.push(home.join("AppData").join("Roaming"));
        bases.push(home.join("AppData").join("Local"));
    }
    bases.iter().any(|base| {
        ["jarvis", "jarvis-host"].iter().any(|app| {
            let dir = base.join(app);
            let dir = dir.canonicalize().unwrap_or(dir);
            #[cfg(windows)]
            return Path::new(&path.to_string_lossy().to_lowercase())
                .starts_with(dir.to_string_lossy().to_lowercase());
            #[cfg(not(windows))]
            path.starts_with(dir)
        })
    })
}

type Id = (u64, u64);

#[derive(PartialEq)]
struct Image {
    data: Vec<u8>,
    id: Id,
    modified: std::time::SystemTime,
    change: (i64, i64, u64),
}

fn read(mut file: File, links: u64) -> Result<Image> {
    let before = file.metadata()?;
    require(before.is_file() && before.len() <= MAX_BYTES as u64)?;
    let stamp = platform::revision(&file, links)?;
    let mut data = Vec::with_capacity(before.len() as usize);
    (&mut file)
        .take(MAX_BYTES as u64 + 1)
        .read_to_end(&mut data)?;
    require(
        data.len() as u64 == before.len()
            && platform::revision(&file, links)? == stamp
            && file.metadata()?.modified()? == before.modified()?,
    )?;
    Ok(Image {
        data,
        id: platform::id(&file)?,
        modified: before.modified()?,
        change: stamp,
    })
}

struct Parent {
    chain: Vec<File>,
    ids: Vec<Id>,
    path: PathBuf,
}

impl Parent {
    #[cfg(unix)]
    fn dir(&self) -> &File {
        self.chain.last().expect("root handle")
    }

    fn open(root: &Path, rel: &Path, create: Option<u32>) -> Result<Self> {
        let mut path = root.to_owned();
        let mut chain = vec![platform::directory(None, &path, None)?];
        for part in rel.parent().ok_or("missing parent")? {
            path.push(part);
            match platform::directory(chain.last(), &path, create) {
                Ok(file) => chain.push(file),
                Err(e) if create.is_none() && e.kind() == ErrorKind::NotFound => break,
                Err(e) => return Err(e.into()),
            }
        }
        let ids = chain.iter().map(platform::id).collect::<Result<Vec<_>>>()?;
        Ok(Self { chain, ids, path })
    }

    fn full(&self, root: &Path, rel: &Path) -> bool {
        self.path == root.join(rel.parent().unwrap_or(Path::new("")))
            && self.chain.len() == rel.components().count()
    }

    fn absent(&self, root: &Path, rel: &Path) -> Result<()> {
        if self.full(root, rel) {
            require(platform::missing(self, rel)?)?;
        }
        Ok(())
    }
}

struct Source<'a> {
    rel: &'a Path,
    parent: Parent,
    image: Image,
}

pub(super) struct Copy<'a> {
    root: PathBuf,
    dest: &'a Path,
    parent: Parent,
    source: Option<Source<'a>>,
}

impl<'a> Copy<'a> {
    pub(super) fn prepare(root: &Path, source: Option<&'a Path>, dest: &'a Path) -> Result<Self> {
        require(!root.symlink_metadata()?.is_symlink())?;
        let root = root.canonicalize()?;
        require(!protected(&root.join(dest)) && source.is_none_or(|s| !protected(&root.join(s))))?;
        let parent = Parent::open(&root, dest, None)?;
        parent.absent(&root, dest)?;
        let source = if let Some(rel) = source {
            let parent = Parent::open(&root, rel, None)?;
            require(parent.full(&root, rel))?;
            let image = read(platform::open(&parent, rel)?, 1)?;
            Some(Source { rel, parent, image })
        } else {
            None
        };
        Ok(Self {
            root,
            dest,
            parent,
            source,
        })
    }

    pub(super) fn data(&self) -> &[u8] {
        self.source.as_ref().map_or(&[], |src| &src.image.data)
    }

    pub(super) fn check(&self) -> Result<()> {
        let parent = Parent::open(&self.root, self.dest, None)?;
        require(
            parent.ids.starts_with(&self.parent.ids) && !protected(&self.root.join(self.dest)),
        )?;
        parent.absent(&self.root, self.dest)?;
        if let Some(src) = &self.source {
            let now = Parent::open(&self.root, src.rel, None)?;
            require(
                now.ids == src.parent.ids
                    && !protected(&self.root.join(src.rel))
                    && read(platform::open(&now, src.rel)?, 1)? == src.image,
            )?;
        }
        Ok(())
    }

    pub(super) fn publish(&self, data: &[u8], over: Over<'_>, folders: u32) -> Result<()> {
        active(over)?;
        require(!data.is_empty() && data.len() <= MAX_BYTES)?;
        self.check()?;
        active(over)?;
        let parent = Parent::open(&self.root, self.dest, Some(folders))?;
        require(parent.ids.starts_with(&self.parent.ids))?;
        #[cfg(unix)]
        alone(parent.dir(), over)?;
        self.check()?;
        platform::stage(&parent, self.dest, |file, links| {
            file.write_all(data)?;
            file.sync_all()?;
            file.rewind()?;
            let written = read(file.try_clone()?, links)?;
            require(written.data == data)?;
            self.check()?;
            require(Parent::open(&self.root, self.dest, None)?.ids == parent.ids)?;
            active(over)?;
            Ok(written.id)
        })
    }
}

/// Hold the folder while a file is added to it, as each program of Jarvis does. Another holds it only
/// for a moment, so wait for it. One without locks is worked in as it is.
#[cfg(unix)]
fn alone(folder: &File, over: Over<'_>) -> Result<()> {
    let until = Instant::now() + Duration::from_secs(5);
    while let Err(TryLockError::WouldBlock) = folder.try_lock() {
        active(over)?;
        require(Instant::now() < until)?;
        thread::sleep(Duration::from_millis(2));
    }
    Ok(())
}

#[cfg(unix)]
mod platform {
    use super::*;
    use rustix::fs::{self as at, AtFlags, Mode, OFlags};
    use std::os::unix::fs::MetadataExt;

    pub(super) fn id(f: &File) -> Result<Id> {
        let m = f.metadata()?;
        Ok((m.dev(), m.ino()))
    }

    pub(super) fn revision(f: &File, links: u64) -> Result<(i64, i64, u64)> {
        let m = f.metadata()?;
        require(m.nlink() == links)?;
        Ok((m.ctime(), m.ctime_nsec(), m.mode().into()))
    }

    pub(super) fn directory(
        parent: Option<&File>,
        path: &Path,
        create: Option<u32>,
    ) -> std::io::Result<File> {
        let flags = OFlags::DIRECTORY | OFlags::NOFOLLOW | OFlags::CLOEXEC | OFlags::RDONLY;
        let Some(dir) = parent else {
            return Ok(at::open(path, flags, Mode::empty())?.into());
        };
        let name = path.file_name().ok_or(ErrorKind::InvalidInput)?;
        if let Some(mode) = create
            && let Err(err) = at::mkdirat(dir, name, Mode::from_raw_mode(mode as _))
            && err != rustix::io::Errno::EXIST
        {
            return Err(err.into());
        }
        Ok(at::openat(dir, name, flags, Mode::empty())?.into())
    }

    pub(super) fn missing(parent: &Parent, rel: &Path) -> Result<bool> {
        Ok(matches!(
            at::statat(
                parent.dir(),
                rel.file_name().ok_or("path")?,
                AtFlags::SYMLINK_NOFOLLOW
            ),
            Err(rustix::io::Errno::NOENT)
        ))
    }

    pub(super) fn open(parent: &Parent, rel: &Path) -> Result<File> {
        Ok(at::openat(
            parent.dir(),
            rel.file_name().ok_or("path")?,
            OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
            Mode::empty(),
        )?
        .into())
    }

    pub(super) fn stage(
        parent: &Parent,
        rel: &Path,
        write: impl FnOnce(&mut File, u64) -> Result<Id>,
    ) -> Result<()> {
        let dir = parent.dir();
        let target = rel.file_name().ok_or("path")?;
        let flags = OFlags::RDWR | OFlags::CLOEXEC;
        let mode = Mode::from_raw_mode(0o600);
        // Publish the actual open file. No visible staging name on filesystems
        // with O_TMPFILE support.
        #[cfg(target_os = "linux")]
        if let Ok(fd) = at::openat(dir, ".", flags | OFlags::TMPFILE, mode) {
            use std::os::fd::AsRawFd;
            let mut f = File::from(fd);
            write(&mut f, 0)?;
            let source = format!("/proc/self/fd/{}", f.as_raw_fd());
            at::linkat(at::CWD, source, dir, target, AtFlags::SYMLINK_FOLLOW)?;
            return Ok(());
        }
        let nonce = getrandom::u64().map_err(|_| "randomness unavailable")?;
        let name = format!(".jarvis-{nonce:016x}");
        let mut file = File::from(at::openat(
            dir,
            &name,
            flags | OFlags::CREATE | OFlags::EXCL | OFlags::NOFOLLOW,
            mode,
        )?);
        let result = write(&mut file, 1).and_then(|id| {
            require(self::id(&open(parent, Path::new(&name))?)? == id)?;
            at::linkat(dir, &name, dir, target, AtFlags::empty())?;
            Ok(())
        });
        let _ = at::unlinkat(dir, &name, AtFlags::empty());
        result
    }
}

#[cfg(windows)]
mod platform {
    use super::*;
    use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
    use winapi_util::file::information;

    pub(super) fn id(f: &File) -> Result<Id> {
        let m = information(f)?;
        Ok((m.volume_serial_number(), m.file_index()))
    }

    pub(super) fn revision(f: &File, links: u64) -> Result<(i64, i64, u64)> {
        let m = information(f)?;
        require(m.number_of_links() == links)?;
        Ok((
            m.creation_time().unwrap_or_default() as i64,
            0,
            m.file_attributes(),
        ))
    }

    fn handle(path: &Path, is_dir: bool) -> std::io::Result<File> {
        // Open reparse points themselves, refuse them and hold directories
        // without FILE_SHARE_DELETE so they cannot be exchanged.
        let f = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(3)
            .custom_flags(0x00200000 | if is_dir { 0x02000000 } else { 0 })
            .open(path)?;
        let m = f.metadata()?;
        if m.file_attributes() & 0x400 != 0 || m.is_dir() != is_dir {
            return Err(ErrorKind::PermissionDenied.into());
        }
        Ok(f)
    }

    pub(super) fn directory(
        _: Option<&File>,
        path: &Path,
        create: Option<u32>,
    ) -> std::io::Result<File> {
        if create.is_some()
            && let Err(e) = std::fs::create_dir(path)
            && e.kind() != ErrorKind::AlreadyExists
        {
            return Err(e);
        }
        handle(path, true)
    }

    pub(super) fn missing(parent: &Parent, rel: &Path) -> Result<bool> {
        Ok(
            matches!(parent.path.join(rel.file_name().ok_or("path")?).symlink_metadata(),Err(e) if e.kind()==ErrorKind::NotFound),
        )
    }

    pub(super) fn open(parent: &Parent, rel: &Path) -> Result<File> {
        Ok(handle(
            &parent.path.join(rel.file_name().ok_or("path")?),
            false,
        )?)
    }

    pub(super) fn stage(
        parent: &Parent,
        rel: &Path,
        write: impl FnOnce(&mut File, u64) -> Result<Id>,
    ) -> Result<()> {
        let mut tmp = tempfile::NamedTempFile::new_in(&parent.path)?;
        let id = write(tmp.as_file_mut(), 1)?;
        require(self::id(&handle(tmp.path(), false)?)? == id)?;
        tmp.persist_noclobber(parent.path.join(rel.file_name().ok_or("path")?))?;
        Ok(())
    }
}
