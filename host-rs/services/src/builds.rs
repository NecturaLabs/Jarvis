//! The builds of the Rust programs that an update puts into a checkout (ADR 0077).
//!
//! A build is found by the digest of its sources, not by a version: [`Wanted::obtain`] works out
//! what the programs of a commit are built from before that commit is checked out. It gets them
//! from this computer, from the builds Jarvis's own workflow published, or from Cargo. A download
//! is used only once its SHA-256 and GitHub's attestation are right. [`put_in_use`] then makes a
//! build the one the checkout runs, with one rename, and keeps the one before.
//!
//! ```text
//! host-rs/target/programs/<digest>/     a build
//! host-rs/target/programs/<digest>/SHA256SUMS   of its programs, as `sha256sum` writes them
//! host-rs/target/programs/current       -> <digest>
//! host-rs/target/release/<program>      -> ../programs/current/<program>, or what Cargo built
//! ```

use std::{
    env, fmt,
    fs::{self, DirBuilder, File, OpenOptions, Permissions},
    io,
    os::unix::fs::{DirBuilderExt as _, PermissionsExt as _, symlink},
    path::{Path, PathBuf},
    process::Command,
    time::{Duration, Instant},
};

use jarvis_program::build::{self, HOST};
use rustix::{
    fs::{CWD, RenameFlags, renameat_with},
    io::Errno,
};
use ruzstd::decoding::StreamingDecoder;
use sha2::{Digest as _, Sha256};
use tar::{Archive, EntryType};

use crate::{
    contract::{UPDATES, of_updates},
    files,
    place::Place,
    steps::harmless,
    systemd::printed,
    ways::{Call, Ended, Ways},
};

/// For a program to say what it was built from.
const SAYS: Duration = Duration::from_secs(10);

/// Why there is no build, or why it could not be put in place.
#[derive(Debug)]
pub enum NoBuild {
    Failed(String),
    /// GitHub's attestation does not say that Jarvis's workflow made what was downloaded.
    Refused(String),
    /// A file or folder of this computer is in the way. Another way to a build would not help.
    Files(io::Error),
}

impl fmt::Display for NoBuild {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Failed(why) | Self::Refused(why) => to.write_str(why),
            Self::Files(why) => {
                to.write_str(&of_updates("not_placed", &[("why", &why.to_string())]))
            }
        }
    }
}

impl std::error::Error for NoBuild {}

impl From<io::Error> for NoBuild {
    fn from(why: io::Error) -> Self {
        Self::Files(why)
    }
}

fn failed(name: &str, about: &[(&str, &str)]) -> NoBuild {
    NoBuild::Failed(of_updates(name, about))
}

/// How the programs that bring a build are run, and who is told.
pub trait Supply: Ways {
    /// Tells the user what takes time.
    fn say(&mut self, line: &str);
    /// Tells of a refused build, also when Cargo then makes one.
    fn warn(&mut self, line: &str);
}

/// Runs `args` in the folder `within`.
fn run(
    ways: &mut dyn Supply,
    args: &[String],
    within: &Path,
    most: Duration,
) -> Result<Ended, NoBuild> {
    ways.run(&Call::of(args, within, most))
        .map_err(NoBuild::Failed)
}

/// The programs a checkout needs: their names, and the digest of what they are built from.
struct Build {
    names: Vec<String>,
    digest: String,
}

impl Build {
    /// Whether every program is in `folder`, whole, runs, and is of these sources.
    fn is_in(&self, folder: &Path) -> bool {
        if !is_whole(folder, &self.names) {
            return false;
        }
        let right = |name| built_from(&folder.join(name)).as_ref() == Some(&self.digest);
        self.names.iter().all(right)
    }
}

/// The line that `sha256sum` writes about a program.
fn sum(program: &Path) -> io::Result<String> {
    let name = program.file_name().unwrap_or_default().to_string_lossy();
    Ok(format!("{}  {name}\n", sha256(program)?))
}

fn sums(folder: &Path, names: &[String]) -> io::Result<String> {
    names.iter().map(|name| sum(&folder.join(name))).collect()
}

/// Whether each program in `folder` still is what the sums beside it say.
fn is_whole(folder: &Path, names: &[String]) -> bool {
    names.iter().all(|name| is_intact(&folder.join(name)))
}

/// Whether a program is there and still is what the sums beside it say. A build from before the
/// sums has none, nor has what Cargo built in the checkout: both count as whole.
pub fn is_intact(program: &Path) -> bool {
    let right = || -> io::Result<bool> {
        let program = fs::canonicalize(program)?; // a link, for a build that is in use
        match fs::read_to_string(program.with_file_name(&UPDATES.programs.sums)) {
            Err(why) if why.kind() == io::ErrorKind::NotFound => Ok(true),
            // A whole line. The last one may lack its end.
            said => Ok(format!("{}\n", said?).contains(&sum(&program)?)),
        }
    };
    right().unwrap_or(false)
}

/// Whether a program that `root` runs is no longer what was put there, or is not there.
pub fn damaged(root: &Path) -> bool {
    let names = build::programs(root, &HOST);
    names.is_ok_and(|names| !is_whole(&release(root), &names))
}

/// Writes the sums of the build in use when it has none: a Jarvis from before them put it there.
///
/// # Errors
///
/// They cannot be written.
pub fn note_sums(root: &Path) -> Result<(), NoBuild> {
    let Some(digest) = in_use(root) else {
        return Ok(());
    };
    let folder = builds(root).join(digest);
    let beside = folder.join(&UPDATES.programs.sums);
    if folder.is_dir() && !beside.exists() {
        let sums = sums(&folder, &build::programs(root, &HOST)?)?;
        files::write(&shown(&beside), sums.as_bytes(), files::OPEN)?;
    }
    Ok(())
}

/// The digest of the sources that the program at `path` says it was built from.
pub fn built_from(path: &Path) -> Option<String> {
    let mut command = Command::new(path);
    let (ended, said) = printed(command.arg("--version").env_clear(), SAYS)?;
    let words: Vec<_> = said.split_whitespace().collect();
    match words.as_slice() {
        [name, _, _, _, "sources", digest, ..]
            if ended.success() && path.file_name()?.to_str() == Some(name) =>
        {
            Some((*digest).to_owned())
        }
        _ => None,
    }
}

/// The tag of the release that holds the build of the sources with this digest.
pub fn tag(digest: &str) -> String {
    format!("host-programs-{}", start_of(digest, 16))
}

fn start_of(digest: &str, most: usize) -> &str {
    digest.get(..most).unwrap_or(digest)
}

/// Where a program is, as `PATH` has it. One that is named with its folder is looked for there.
pub fn find(name: &str, place: &Place) -> Option<PathBuf> {
    if name.contains('/') {
        return Some(PathBuf::from(name)).filter(|path| runs(path));
    }
    let mut found = env::split_paths(&place.search).map(|folder| folder.join(name));
    found.find(|path| runs(path))
}

/// Where Cargo is. `None` on a computer without it.
pub fn cargo(place: &Place) -> Option<PathBuf> {
    let own = || Some(place.folders.home.join(".cargo/bin/cargo"));
    find("cargo", place).or_else(own).filter(|path| runs(path))
}

pub fn runs(path: &Path) -> bool {
    let found = fs::metadata(path);
    found.is_ok_and(|found| found.is_file() && found.permissions().mode() & 0o111 != 0)
}

/// How a build may be had.
pub struct Wanted<'a> {
    pub place: &'a Place,
    /// What the processor is called. Builds are published for one kind.
    pub machine: &'a str,
    /// For the download of a published build and its checks.
    pub published: Duration,
    /// Whether Cargo may build one when no published build can be used.
    pub compiles: bool,
}

impl<'a> Wanted<'a> {
    /// As an update wants it.
    pub fn new(place: &'a Place) -> Self {
        Self {
            place,
            machine: env::consts::ARCH,
            published: Duration::from_secs(UPDATES.programs.published_s),
            compiles: true,
        }
    }

    /// Has the programs of `revision` ready in `root`, and returns their digest for
    /// [`put_in_use`]. Nothing the checkout runs changes. A commit from before the list of programs
    /// has none.
    ///
    /// # Errors
    ///
    /// There is no build to be had.
    pub fn obtain(
        &self,
        root: &Path,
        revision: &str,
        ways: &mut dyn Supply,
    ) -> Result<Option<String>, NoBuild> {
        let listed = format!("{revision}:{}", HOST.name());
        let asked = ["git", "cat-file", "-e", &listed].map(String::from);
        if run(ways, &asked, root, export_time())?.code != 0 {
            return Ok(None);
        }
        let work = workplace(root)?;
        let sources = sources(root, revision, work.path(), ways)?;
        let build = Build {
            names: build::programs(&sources, &HOST)?,
            digest: build::digest(&sources, &HOST)?,
        };
        let kept = builds(root).join(&build.digest);
        if !build.is_in(&release(root)) && !build.is_in(&kept) {
            let ready = self.got(work.path(), &build, ways)?;
            fs::create_dir_all(builds(root))?;
            put(&ready, &kept, &build.names)?;
        }
        Ok(Some(build.digest))
    }

    /// A new folder with the published build, or else with one Cargo made.
    fn got(&self, work: &Path, build: &Build, ways: &mut dyn Supply) -> Result<PathBuf, NoBuild> {
        ways.say(&of_updates("getting", &[]));
        let refused = match self.published(work, build, ways) {
            Err(refused @ (NoBuild::Failed(_) | NoBuild::Refused(_))) => refused,
            done => return done,
        };
        let why = refused.to_string();
        if matches!(refused, NoBuild::Refused(_)) {
            ways.warn(&why);
        }
        if !self.compiles {
            return Err(refused);
        }
        let Some(compiler) = cargo(self.place) else {
            return Err(failed("no_cargo", &[("why", &why)]));
        };
        ways.say(&of_updates("compiling", &[("why", &why)]));
        compiled(work, build, &compiler, ways)
    }

    /// Downloads the published build, checks it, and only then unpacks it.
    fn published(
        &self,
        work: &Path,
        build: &Build,
        ways: &mut dyn Supply,
    ) -> Result<PathBuf, NoBuild> {
        let facts = &UPDATES.programs;
        if self.machine != facts.machine {
            return Err(failed("other_machine", &[("machine", self.machine)]));
        }
        // Before anything is downloaded that could not be checked.
        let gh = find("gh", self.place).ok_or_else(|| failed("no_gh", &[]))?;
        let until = Instant::now() + self.published;
        let (folder, ready) = (work.join("download"), work.join("ready"));
        fs::create_dir(&folder)?;
        let download = Download {
            archive: folder.join(&facts.archive),
            sum: folder.join(format!("{}.sha256", facts.archive)),
            attestation: folder.join(format!("{}.sigstore.json", facts.archive)),
            folder,
        };
        for (path, most) in [
            (&download.sum, facts.small_bytes),
            (&download.attestation, facts.small_bytes),
            (&download.archive, facts.most_bytes),
        ] {
            self.download(&tag(&build.digest), path, most, ways, left(until)?)?;
        }
        download.check(&gh, ways, until)?;
        if let Err(why) = unpack(&download.archive, &ready, build) {
            fs::remove_dir_all(&ready)?; // for what Cargo builds in its place
            return Err(why);
        }
        Ok(ready)
    }

    fn download(
        &self,
        tag: &str,
        path: &Path,
        most: u64,
        ways: &mut dyn Supply,
        time: Duration,
    ) -> Result<(), NoBuild> {
        let curl = find("curl", self.place).ok_or_else(|| failed("no_curl", &[]))?;
        let name = path.file_name().unwrap_or_default().to_string_lossy();
        let repository = &UPDATES.programs.repository;
        let address = format!("https://github.com/{repository}/releases/download/{tag}/{name}");
        let args = [
            &shown(&curl),
            "--disable", // first, so that no settings of the user's own apply
            "--silent",
            "--show-error",
            "--fail",
            "--location",
            "--max-redirs",
            "5",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--connect-timeout",
            "15",
            "--max-time",
            &format!("{:.0}", time.as_secs_f64()),
            "--retry",
            "2",
            "--retry-max-time",
            &format!("{:.0}", time.as_secs_f64() / 3.0),
            "--max-filesize",
            &most.to_string(),
            "--output",
            &shown(path),
            "--write-out",
            "%{http_code}",
            &address,
        ];
        let within = path.parent().unwrap_or(path);
        let done = run(ways, &args.map(String::from), within, time)?;
        if done.code != 0 && done.out.trim() == "404" {
            return Err(failed("not_published", &[]));
        }
        if done.code != 0 || !path.is_file() {
            return Err(failed("not_downloaded", &[("why", &last_line(&done.err))]));
        }
        Ok(())
    }
}

/// What was downloaded of one build.
struct Download {
    folder: PathBuf,
    archive: PathBuf,
    sum: PathBuf,
    attestation: PathBuf,
}

impl Download {
    /// Sees that the archive is whole and that Jarvis's workflow made it from its branch.
    fn check(&self, gh: &Path, ways: &mut dyn Supply, until: Instant) -> Result<(), NoBuild> {
        let said = fs::read(&self.sum)?;
        let said = String::from_utf8_lossy(&said);
        let found = sha256(&self.archive)?;
        if said.split_whitespace().next() != Some(&found) {
            return Err(failed("not_whole", &[]));
        }
        let facts = &UPDATES.programs;
        // Without a login, since the attestation is a file here. `gh` gets Sigstore's keys itself.
        let args = [
            &shown(gh),
            "attestation",
            "verify",
            &shown(&self.archive),
            "--bundle",
            &shown(&self.attestation),
            "--hostname",
            "github.com",
            "--repo",
            &facts.repository,
            "--cert-identity", // the whole name: `--signer-workflow` was a prefix in older versions
            &format!("https://github.com/{}@{}", facts.workflow, facts.branch),
            "--source-ref",
            &facts.branch,
            "--deny-self-hosted-runners",
        ];
        let done = run(ways, &args.map(String::from), &self.folder, left(until)?)?;
        if done.code != 0 {
            let why = last_line(&done.err);
            return Err(NoBuild::Refused(of_updates("refused", &[("why", &why)])));
        }
        Ok(())
    }
}

fn sha256(path: &Path) -> io::Result<String> {
    let mut whole = Sha256::new();
    io::copy(&mut File::open(path)?, &mut Digesting(&mut whole))?;
    let bytes = whole.finalize();
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

/// Takes what is written into a digest.
struct Digesting<'a>(&'a mut Sha256);

impl io::Write for Digesting<'_> {
    fn write(&mut self, part: &[u8]) -> io::Result<usize> {
        self.0.update(part);
        Ok(part.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

/// The time left for a published build.
fn left(until: Instant) -> Result<Duration, NoBuild> {
    let left = until.saturating_duration_since(Instant::now());
    if left < Duration::from_secs(1) {
        return Err(failed("too_long", &[]));
    }
    Ok(left)
}

/// Puts the programs of a checked `archive` into the new `folder`, and sees that they run.
fn unpack(archive: &Path, folder: &Path, build: &Build) -> Result<(), NoBuild> {
    DirBuilder::new().mode(0o755).create(folder)?;
    let packed = StreamingDecoder::new(io::BufReader::new(File::open(archive)?));
    let mut files = Archive::new(packed.map_err(|_| failed("not_unpacked", &[]))?);
    let mut missing: Vec<_> = build.names.iter().collect();
    for file in files.entries().map_err(of_archive)? {
        let mut file = file.map_err(of_archive)?;
        let path = file.path_bytes();
        let Some(name) = build.names.iter().find(|name| name.as_bytes() == &*path) else {
            continue;
        };
        let still = missing.iter().position(|one| *one == name);
        let usable = file.header().entry_type().is_file();
        let (Some(at), true) = (still, usable && file.size() <= UPDATES.programs.most_bytes) else {
            return Err(failed("no_program", &[("program", name)]));
        };
        missing.swap_remove(at);
        let path = folder.join(name);
        let fresh = OpenOptions::new().write(true).create_new(true).open(&path);
        io::copy(&mut file, &mut fresh?).map_err(of_archive)?;
        fs::set_permissions(&path, Permissions::from_mode(0o755))?;
    }
    if !missing.is_empty() {
        return Err(failed("not_unpacked", &[]));
    }
    if !build.is_in(folder) {
        return Err(failed("not_of_sources", &[]));
    }
    Ok(())
}

/// What went wrong while an archive was unpacked: the system's own errors are about this
/// computer's files, and the others are about the archive.
fn of_archive(why: io::Error) -> NoBuild {
    match why.raw_os_error() {
        Some(_) => why.into(),
        None => failed("not_unpacked", &[]),
    }
}

/// Builds the exported sources with Cargo, away from the build the checkout runs.
fn compiled(
    work: &Path,
    build: &Build,
    compiler: &Path,
    ways: &mut dyn Supply,
) -> Result<PathBuf, NoBuild> {
    let target = work.join("build");
    let args = [
        "nice",
        "-n",
        "19",
        &shown(compiler),
        "build",
        "--release",
        "--locked",
        "--manifest-path",
        &shown(&work.join("sources/host-rs/Cargo.toml")),
        "--target-dir", // named because the settings of Cargo can move it
        &shown(&target),
    ];
    let most = Duration::from_secs(UPDATES.programs.build_s);
    let done = run(ways, &args.map(String::from), work, most)?;
    if done.code != 0 {
        return Err(failed("compile_failed", &[("why", &last_line(&done.err))]));
    }
    let (built, ready) = (target.join("release"), work.join("ready"));
    if !build.is_in(&built) {
        let names = build.names.join(", ");
        return Err(failed("compiled_other", &[("names", &names)]));
    }
    keep(&built, &ready, &build.names)?;
    Ok(ready)
}

/// Writes what the programs of `revision` are built from to a folder, and returns it.
fn sources(
    root: &Path,
    revision: &str,
    work: &Path,
    ways: &mut dyn Supply,
) -> Result<PathBuf, NoBuild> {
    let packed = work.join("sources.tar");
    let output = format!("--output={}", shown(&packed));
    let pack = ["git", "archive", "--format=tar", &output, revision, "--"];
    let mut pack: Vec<_> = pack.map(String::from).into();
    pack.extend(UPDATES.programs.folders.iter().cloned());
    let done = run(ways, &pack, root, export_time())?;
    if done.code != 0 {
        return Err(failed("no_sources", &[("why", &last_line(&done.err))]));
    }
    let sources = work.join("sources");
    fs::create_dir(&sources)?;
    unpack_sources(&packed, &sources)?;
    fs::remove_file(packed)?;
    Ok(sources)
}

/// Unpacks what Git packed. `tar` itself writes nothing outside `folder`. A link that leads out of
/// it is refused too, before anything is read through it.
fn unpack_sources(packed: &Path, folder: &Path) -> io::Result<()> {
    Archive::new(File::open(packed)?).unpack(folder)?;
    let whole = fs::canonicalize(folder)?;
    let mut links = Archive::new(File::open(packed)?);
    for entry in links.entries()? {
        let entry = entry?;
        let path = entry.path()?;
        if entry.header().entry_type() != EntryType::Symlink {
            continue;
        }
        let to = entry.link_name()?.unwrap_or_default();
        let inside = match fs::canonicalize(folder.join(&path)) {
            Ok(real) => real.starts_with(&whole),
            Err(why) => why.kind() == io::ErrorKind::NotFound && stays(&path, &to),
        };
        if !inside {
            let why = format!("the link {} leads out of the sources", path.display());
            return Err(io::Error::other(why));
        }
    }
    Ok(())
}

/// Whether a link at `path` to `to`, where nothing is, stays below the folder both are seen from.
fn stays(path: &Path, to: &Path) -> bool {
    let mut depth = path.components().count().saturating_sub(1);
    to.components().all(|part| match part {
        std::path::Component::Normal(_) => {
            depth += 1;
            true
        }
        std::path::Component::CurDir => true,
        std::path::Component::ParentDir => depth.checked_sub(1).map(|less| depth = less).is_some(),
        _ => false,
    })
}

/// The digest of the build that `root` runs. `None` when it has no whole one.
pub fn in_use(root: &Path) -> Option<String> {
    let names = build::programs(root, &HOST).ok()?;
    if !is_whole(&release(root), &names) {
        return None; // and none of them is started
    }
    let digest = built_from(&release(root).join(names.first()?))?;
    let build = Build { names, digest };
    build.is_in(&release(root)).then_some(build.digest)
}

/// Whether the programs that `root` runs are whole and of the sources it has now. A version from
/// before there was a list of them needs none.
///
/// # Errors
///
/// The sources cannot be read.
pub fn is_current(root: &Path) -> io::Result<bool> {
    if !root.join(HOST.name()).is_file() {
        return Ok(true);
    }
    let build = Build {
        names: build::programs(root, &HOST)?,
        digest: build::digest(root, &HOST)?,
    };
    Ok(build.is_in(&release(root)))
}

/// Keeps the build that `root` runs, for the way back, and returns its digest. Called while the
/// checkout still is the one that build belongs to.
///
/// # Errors
///
/// It could not be copied.
pub fn save(root: &Path) -> Result<Option<String>, NoBuild> {
    let Some(digest) = in_use(root) else {
        return Ok(None);
    };
    let kept = builds(root).join(&digest);
    let names = build::programs(root, &HOST)?;
    let build = Build { names, digest };
    if !build.is_in(&kept) {
        keep(&release(root), &kept, &build.names)?; // Cargo built it in `root`
    }
    Ok(Some(build.digest))
}

/// Makes the build with this digest the one that `root` runs, and deletes all but it and `before`.
///
/// # Errors
///
/// That build is not there, or cannot be put in place.
pub fn put_in_use(root: &Path, digest: &str, before: Option<&str>) -> Result<(), NoBuild> {
    if !turn(root, digest)? {
        return Ok(());
    }
    for other in fs::read_dir(builds(root))? {
        let other = other?;
        let name = other.file_name();
        if other.file_type()?.is_dir()
            && name != digest
            && Some(&*name) != before.map(AsRef::as_ref)
        {
            fs::remove_dir_all(other.path())?;
        }
    }
    Ok(())
}

/// Has the programs of the commit `root` is at put right, and touches no other build that is kept.
///
/// # Errors
///
/// There is no build to be had, or it cannot be put in place.
pub fn repair(root: &Path, wanted: &Wanted<'_>, ways: &mut dyn Supply) -> Result<(), NoBuild> {
    if let Some(digest) = wanted.obtain(root, "HEAD", ways)? {
        turn(root, &digest)?;
    }
    Ok(())
}

/// Makes the build with this digest the one that `root` runs. Returns whether it was not already.
fn turn(root: &Path, digest: &str) -> Result<bool, NoBuild> {
    let build = Build {
        names: build::programs(root, &HOST)?,
        digest: digest.to_owned(),
    };
    let (release, builds) = (release(root), builds(root));
    if build.is_in(&release) {
        return Ok(false);
    }
    if !build.is_in(&builds.join(digest)) {
        let about = [("digest", start_of(digest, 12))];
        return Err(failed("not_there", &about));
    }
    // The rename of `current` switches every program at once. The links to it are made once.
    link(&builds.join("current"), Path::new(digest))?;
    fs::create_dir_all(&release)?;
    for name in &build.names {
        link(
            &release.join(name),
            &Path::new("../programs/current").join(name),
        )?;
    }
    if !build.is_in(&release) {
        return Err(failed("not_put", &[("folder", &shown(&release))]));
    }
    Ok(true)
}

/// A folder beside the builds, so that a rename can move one there. It goes with what is returned.
/// `target` is ignored by Git in every version, so nothing here makes a checkout dirty.
fn workplace(root: &Path) -> io::Result<tempfile::TempDir> {
    const NAME: &str = "update-";
    let target = root.join("host-rs/target");
    fs::create_dir_all(&target)?;
    for left in fs::read_dir(&target)? {
        let left = left?;
        // By an update that was killed. One runs at a time.
        if left
            .file_name()
            .as_encoded_bytes()
            .starts_with(NAME.as_bytes())
        {
            let _ = fs::remove_dir_all(left.path());
        }
    }
    tempfile::Builder::new().prefix(NAME).tempdir_in(&target)
}

fn release(root: &Path) -> PathBuf {
    root.join("host-rs/target/release")
}

fn builds(root: &Path) -> PathBuf {
    root.join("host-rs/target/programs")
}

/// Copies the programs in `folder` to `kept`, which is there whole or not at all.
fn keep(folder: &Path, kept: &Path, names: &[String]) -> io::Result<()> {
    let mut part = kept.as_os_str().to_owned();
    part.push(".part");
    let part = PathBuf::from(part);
    let _ = fs::remove_dir_all(&part);
    fs::create_dir_all(&part)?;
    for name in names {
        fs::copy(folder.join(name), part.join(name))?;
    }
    put(&part, kept, names)
}

/// Renames a whole build to `kept`, with its sums, and with every byte of it on the drive first.
/// Without that, a power cut soon after an update can leave programs that are empty.
///
/// What was at `kept` is damaged, a part of a build, or runs no longer. It may still be in use, so
/// both change places in one step and it is deleted afterwards.
fn put(ready: &Path, kept: &Path, names: &[String]) -> io::Result<()> {
    let beside = ready.join(&UPDATES.programs.sums);
    let sums = sums(ready, names)?;
    files::write(&shown(&beside), sums.as_bytes(), files::OPEN)?;
    for program in fs::read_dir(ready)? {
        File::open(program?.path())?.sync_all()?;
    }
    File::open(ready)?.sync_all()?;
    let mut old = ready.to_owned();
    if kept.exists() {
        match renameat_with(CWD, ready, CWD, kept, RenameFlags::EXCHANGE) {
            Ok(()) => {}
            // This drive cannot do that.
            Err(Errno::INVAL | Errno::NOSYS) => old = replace(ready, kept)?,
            Err(why) => return Err(why.into()), // such as no room, which two renames need as well
        }
    } else {
        fs::rename(ready, kept)?;
    }
    File::open(kept.parent().unwrap_or(kept))?.sync_all()?;
    let _ = fs::remove_dir_all(old); // the new one is in place
    Ok(())
}

/// Renames a build to `kept` in two steps, and returns where the one before is now. When the second
/// step fails, the one before goes back.
fn replace(ready: &Path, kept: &Path) -> io::Result<PathBuf> {
    let mut before = ready.as_os_str().to_owned();
    before.push(".before");
    let before = PathBuf::from(before);
    let _ = fs::remove_dir_all(&before); // of an update that was killed here
    fs::rename(kept, &before)?;
    if let Err(why) = fs::rename(ready, kept) {
        let _ = fs::rename(&before, kept);
        return Err(why);
    }
    Ok(before)
}

/// Makes `path` a link to `to` in one step, whatever file or link was there.
fn link(path: &Path, to: &Path) -> io::Result<()> {
    if fs::read_link(path).is_ok_and(|now| now == to) {
        return Ok(());
    }
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    let fresh = path.with_file_name(format!(".{name}.new"));
    if fresh.symlink_metadata().is_ok() {
        fs::remove_file(&fresh)?;
    }
    symlink(to, &fresh)?;
    fs::rename(fresh, path)
}

fn export_time() -> Duration {
    Duration::from_secs(UPDATES.programs.export_s)
}

fn shown(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

fn last_line(said: &str) -> String {
    match said.trim().lines().last() {
        Some(line) => harmless(line.trim()).chars().take(200).collect(),
        None => of_updates("silent", &[]),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_new_build_and_a_damaged_one_change_places_in_one_step() {
        let folder = tempfile::tempdir().unwrap();
        let (ready, kept) = (folder.path().join("ready"), folder.path().join("kept"));
        for (place, content) in [(&ready, "whole"), (&kept, "damaged")] {
            fs::create_dir(place).unwrap();
            fs::write(place.join("jarvis-ctl"), content).unwrap();
        }
        put(&ready, &kept, &["jarvis-ctl".to_owned()]).unwrap();
        assert_eq!(fs::read(kept.join("jarvis-ctl")).unwrap(), b"whole");
        // Two renames, with nothing at `kept` in between, would have left `ready.before`.
        let left: Vec<_> = fs::read_dir(folder.path()).unwrap().collect();
        assert_eq!(left.len(), 1);
    }

    #[test]
    fn a_drive_that_cannot_swap_never_is_without_a_build() {
        let folder = tempfile::tempdir().unwrap();
        let (ready, kept) = (folder.path().join("ready"), folder.path().join("kept"));
        let before = folder.path().join("ready.before"); // of an update that was killed there
        for (place, content) in [(&kept, "damaged"), (&before, "older")] {
            fs::create_dir(place).unwrap();
            fs::write(place.join("jarvis-ctl"), content).unwrap();
        }
        replace(&ready, &kept).unwrap_err(); // there is no such folder
        assert_eq!(fs::read(kept.join("jarvis-ctl")).unwrap(), b"damaged");

        fs::create_dir(&ready).unwrap();
        fs::write(ready.join("jarvis-ctl"), "whole").unwrap();
        for old in [&kept, &before] {
            fs::create_dir_all(old).unwrap();
            fs::write(old.join("jarvis-ctl"), "damaged").unwrap();
        }
        assert_eq!(replace(&ready, &kept).unwrap(), before);
        assert_eq!(fs::read(kept.join("jarvis-ctl")).unwrap(), b"whole");
        assert_eq!(fs::read(before.join("jarvis-ctl")).unwrap(), b"damaged");
    }

    #[test]
    fn a_line_of_the_sums_counts_without_its_end() {
        let folder = tempfile::tempdir().unwrap();
        let (names, program) = (["jarvis-ctl".to_owned()], folder.path().join("jarvis-ctl"));
        fs::write(&program, "whole").unwrap();
        let line = sum(&program).unwrap();
        fs::write(folder.path().join(&UPDATES.programs.sums), line.trim_end()).unwrap();
        assert!(is_whole(folder.path(), &names));
        fs::write(&program, "wholf").unwrap();
        assert!(!is_whole(folder.path(), &names));
    }
    #[test]
    fn sums_that_do_not_name_each_program_vouch_for_none() {
        let folder = tempfile::tempdir().unwrap();
        let (name, sums) = ("jarvis-ctl", folder.path().join(&UPDATES.programs.sums));
        fs::write(folder.path().join(name), "whole").unwrap();
        let other = format!("{}  {name}\n", "0".repeat(64));
        for said in [&b""[..], b"x", b"\xff", other.as_bytes()] {
            fs::write(&sums, said).unwrap();
            assert!(!is_whole(folder.path(), &[name.to_owned()]), "{said:?}");
        }
    }

    #[test]
    fn an_archive_cannot_put_a_link_in_the_place_of_a_program() {
        let folder = tempfile::tempdir().unwrap();
        let mut packed = tar::Builder::new(Vec::new());
        let mut link = tar::Header::new_gnu();
        link.set_entry_type(EntryType::Symlink);
        link.set_size(0);
        packed
            .append_link(&mut link, "jarvis-ctl", "/bin/sh")
            .unwrap();
        let level = ruzstd::encoding::CompressionLevel::Fastest;
        let packed = ruzstd::encoding::compress_to_vec(&*packed.into_inner().unwrap(), level);
        let (archive, to) = (folder.path().join("a"), folder.path().join("to"));
        fs::write(&archive, packed).unwrap();
        let build = Build {
            names: vec!["jarvis-ctl".to_owned()],
            digest: String::new(),
        };
        let why = unpack(&archive, &to, &build).unwrap_err().to_string();
        assert_eq!(
            why,
            failed("no_program", &[("program", "jarvis-ctl")]).to_string()
        );
        assert_eq!(fs::read_dir(to).unwrap().count(), 0);
    }
}
