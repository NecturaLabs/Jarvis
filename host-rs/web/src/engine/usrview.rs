//! What a sandbox shows of this computer: only the programs it may run. `webchat/usrview.py` in
//! Rust.
//!
//! /usr starts empty in the sandbox and gets back only the allowed tools, the folders that they, the
//! compilers and the languages need, and the libraries and headers those use. Nobody in a sandbox
//! can list what else is installed. A name that is missing here is skipped.

use std::{
    collections::{BTreeSet, HashMap, HashSet},
    ffi::{OsStr, OsString},
    fs,
    io::Read as _,
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::{Arc, Mutex, PoisonError},
    time::SystemTime,
};

use jarvis_contracts::Json;
use jarvis_local::layout::{self, Place};

const SHOWN: Json = Json::new(include_str!("../../../../contracts/sandbox/view.json"));
const PROGRAMS: [&str; 149] = SHOWN.at("programs").list();
const LIBRARIES: [&str; 29] = SHOWN.at("libraries").list();
/// Packages somebody added to the folders above.
const EMPTIED: [&str; 2] = SHOWN.at("emptied").list();
/// npm and the packages the system ships it with, which stay.
const KEPT: [&str; 5] = SHOWN.at("kept").list();
/// What the compilers link a program against, named in no library's own list of needs.
const LINKED: [&str; 26] = SHOWN.at("linked").list();
/// Libraries a program opens by name while it runs, named in no such list either.
const OPENED: [&str; 4] = SHOWN.at("opened").list();
const SHARED: [&str; 24] = SHOWN.at("shared").list();
/// The packages whose headers the compilers need.
const HEADERS: [&str; 6] = SHOWN.at("headers").list();
/// Files that describe the computer rather than the sandbox.
pub const UNREADABLE: [&str; 16] = SHOWN.at("unreadable").list();

/// Links in /usr to its own folders, kept so that programs find them by either name.
const LINKS: [&str; 2] = ["sbin", "lib64"];
const REA: &str = "scripts/rea.mjs";
const LDD_BATCH: usize = 200;
const LDD_SECONDS: &str = "60";

/// Where the programs of this computer are.
pub struct Computer {
    pub usr: PathBuf,
    /// What the package manager says of each package's files.
    pub records: PathBuf,
    /// Folders of programs that must keep running too, such as Jarvis's own packages.
    pub extra: Vec<PathBuf>,
    /// The package of the reverse engineering tool, where it is installed.
    pub rea: Option<PathBuf>,
}

/// The options of one computer, worked out again after an update adds or removes files.
#[derive(Default)]
pub struct View(Mutex<Option<(Changes, Arc<[OsString]>)>>);

/// When each folder last changed: a library that an update renamed never leaves a stale option.
type Changes = Vec<Option<SystemTime>>;

impl View {
    /// The options after the one that mounts /usr. It asks the loader once, which takes a while.
    pub fn of(&self, computer: &Computer) -> Arc<[OsString]> {
        let changes = computer.changes();
        let mut known = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some((of, options)) = &*known
            && *of == changes
        {
            return options.clone();
        }
        let options: Arc<[OsString]> = build(computer).into();
        *known = Some((changes, options.clone()));
        options
    }
}

impl Computer {
    /// What it has beside /usr where programs look for others and for their libraries.
    pub fn places(&self) -> Vec<Place> {
        let root = self.usr.parent().unwrap_or(Path::new("/"));
        layout::places(root, &["/bin", "/lib", "/lib64"], &["/usr"])
    }

    fn changes(&self) -> Changes {
        let usr = ["bin", "include", "share"].map(|name| self.usr.join(name));
        let rea = self.rea.as_ref().map(|rea| rea.join("scripts"));
        usr.iter()
            .chain(&library_folders(&self.usr))
            .chain([&self.records])
            .chain(&rea)
            .map(|folder| fs::metadata(folder).and_then(|it| it.modified()).ok())
            .collect()
    }
}

/// Options of `bwrap`.
#[derive(Default)]
struct Options(Vec<OsString>);

impl Options {
    fn put(&mut self, option: &str, parts: &[&OsStr]) {
        self.0.push(option.into());
        self.0.extend(parts.iter().map(|part| (*part).to_owned()));
    }

    fn show(&mut self, path: &Path) {
        self.put("--ro-bind-try", &[path.as_os_str(), path.as_os_str()]);
    }

    /// Shows a file as it is: a link stays a link to the same file.
    fn place(&mut self, path: &Path, placed: &mut HashSet<PathBuf>) {
        let Ok(about) = fs::symlink_metadata(path) else {
            return;
        };
        if !placed.insert(path.to_owned()) {
            return;
        }
        if !about.is_symlink() {
            self.show(path);
            return;
        }
        // A script found through a link still finds the files beside it, and a link to a file in
        // the same folder brings that file along.
        if let Ok(to) = fs::read_link(path) {
            self.put("--symlink", &[to.as_os_str(), path.as_os_str()]);
        }
        if let Ok(target) = path.canonicalize()
            && target.parent() == path.parent()
        {
            self.place(&target, placed);
        }
    }
}

fn is_folder(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|it| it.is_dir())
}

/// The folders of `root` with these names that are there and no links.
fn folders(root: &Path, names: &[&str]) -> Vec<PathBuf> {
    let all = names.iter().map(|name| root.join(name));
    all.filter(|path| is_folder(path)).collect()
}

fn build(computer: &Computer) -> Vec<OsString> {
    let usr = &computer.usr;
    let mut shown = Options::default();
    shown.put("--tmpfs", &[usr.as_os_str()]);
    for link in LINKS.map(|name| usr.join(name)) {
        if let Ok(to) = fs::read_link(&link) {
            shown.put("--symlink", &[to.as_os_str(), link.as_os_str()]);
        }
    }
    let mut placed = HashSet::new();
    for name in PROGRAMS {
        shown.place(&usr.join("bin").join(name), &mut placed);
    }
    libraries(&mut shown, usr, &computer.extra);
    headers(&mut shown, usr, &computer.records);
    for folder in folders(&usr.join("share"), &SHARED) {
        shown.show(&folder);
    }
    if let Some(rea) = &computer.rea {
        let entry = rea.join(REA);
        if entry.is_file() && entry.canonicalize().is_ok_and(|it| it == entry) {
            let to = usr.join("lib/jarvis-rea");
            shown.put("--ro-bind-try", &[rea.as_os_str(), to.as_os_str()]);
            let link = usr.join("bin/rea");
            shown.put("--symlink", &[to.join(REA).as_os_str(), link.as_os_str()]);
        }
    }
    shown.put("--remount-ro", &[usr.as_os_str()]);
    shown.0
}

/// Shows /usr/lib with the kept folders and the libraries in use.
fn libraries(shown: &mut Options, usr: &Path, extra: &[PathBuf]) {
    let lib = usr.join("lib");
    if !lib.is_dir() {
        return;
    }
    let whole = folders(&lib, &LIBRARIES);
    let emptied = EMPTIED.map(|name| lib.join(name));
    let kept: Vec<_> = KEPT.map(|name| lib.join(name)).into_iter().collect();
    let kept: Vec<_> = kept.into_iter().filter(|path| path.is_dir()).collect();
    // What an opened library needs is shown too.
    let named = PROGRAMS.map(|name| usr.join("bin").join(name)).into_iter();
    let mut programs: BTreeSet<PathBuf> = named
        .chain(OPENED.map(|name| lib.join(name)))
        .filter_map(|path| path.canonicalize().ok())
        .filter(|path| is_program(path))
        .collect();
    for folder in whole.iter().chain(extra) {
        programs_in(folder, &emptied, &mut programs);
    }
    for folder in folders(&usr.join("share"), &["dotnet"]).iter().chain(&kept) {
        programs_in(folder, &[], &mut programs);
    }
    whole.iter().for_each(|folder| shown.show(folder));
    for folder in emptied.iter().filter(|folder| folder.is_dir()) {
        shown.put("--tmpfs", &[folder.as_os_str()]);
    }
    kept.iter().for_each(|folder| shown.show(folder));
    let programs: Vec<PathBuf> = programs.into_iter().collect();
    let folders = library_folders(usr);
    let mut all = needed(&programs, &folders);
    all.extend(LINKED.iter().chain(&OPENED).map(|name| lib.join(name)));
    let mut placed = HashSet::new();
    for path in all {
        shown.place(&path, &mut placed);
    }
}

/// The folders that hold a system's libraries: /usr/lib, and beside it the loader's own folder and
/// the one named after the kind of computer, where a system has them.
fn library_folders(usr: &Path) -> Vec<PathBuf> {
    let lib = usr.join("lib");
    let mut found = folders(usr, &["lib64"]);
    for entry in fs::read_dir(&lib).into_iter().flatten().flatten() {
        let is_kind = entry.file_name().to_string_lossy().ends_with("-linux-gnu");
        if is_kind && is_folder(&entry.path()) {
            found.push(entry.path());
        }
    }
    found.push(lib);
    found
}

/// Whether it is a compiled program or library: those load others.
fn is_program(path: &Path) -> bool {
    let mut start = [0; 4];
    let read = fs::File::open(path).and_then(|mut file| file.read_exact(&mut start));
    read.is_ok() && start == *b"\x7fELF"
}

/// Whether a file can be a program, or a library by its name: only those are opened. There are tens
/// of thousands of others.
fn may_load(file: &fs::DirEntry) -> bool {
    let name = file.file_name();
    let name = name.to_string_lossy();
    name.contains(".so")
        || name.ends_with(".node")
        || file
            .metadata()
            .is_ok_and(|info| info.permissions().mode() & 0o111 != 0)
}

/// Finds the compiled files in a folder, but for the `skipped` folders. No link is followed.
fn programs_in(folder: &Path, skipped: &[PathBuf], found: &mut BTreeSet<PathBuf>) {
    let mut folders = vec![folder.to_owned()];
    while let Some(folder) = folders.pop() {
        for entry in fs::read_dir(folder).into_iter().flatten().flatten() {
            let path = entry.path();
            match entry.file_type() {
                Ok(kind) if kind.is_dir() => {
                    if !skipped.contains(&path) {
                        folders.push(path);
                    }
                }
                Ok(kind) if kind.is_file() && may_load(&entry) && is_program(&path) => {
                    found.insert(path);
                }
                _ => {}
            }
        }
    }
}

/// The libraries directly in these folders that the files load, by asking the loader.
fn needed(files: &[PathBuf], folders: &[PathBuf]) -> BTreeSet<PathBuf> {
    let mut needed = BTreeSet::new();
    for batch in files.chunks(LDD_BATCH) {
        let asked = Command::new("/usr/bin/timeout")
            .args([LDD_SECONDS, "/usr/bin/ldd"])
            .args(batch)
            .env_clear() // what is set for this program may name other libraries
            .stdin(Stdio::null())
            .stderr(Stdio::null())
            .output();
        let Ok(told) = asked else { continue };
        if told.status.code() == Some(124) {
            continue; // It took too long.
        }
        needed.extend(named(&String::from_utf8_lossy(&told.stdout), folders));
    }
    needed
}

/// The libraries of these folders in what the loader `told`, each with the file that it leads to in
/// another of them.
fn named(told: &str, folders: &[PathBuf]) -> BTreeSet<PathBuf> {
    let ours: HashMap<PathBuf, &PathBuf> = folders
        .iter()
        .filter_map(|folder| Some((folder.canonicalize().ok()?, folder)))
        .collect();
    let in_ours = |path: &Path| Some(ours.get(path.parent()?)?.join(path.file_name()?));
    // The loader is named through /lib64, a link.
    let mut led: HashMap<PathBuf, Option<PathBuf>> = HashMap::new();
    let mut named = BTreeSet::new();
    for line in told.lines() {
        // A library is named after "=>", the loader itself first on its own line.
        let found = line.split_once("=>").map_or(line, |(_, found)| found);
        let Some(path) = found.split_whitespace().next().map(Path::new) else {
            continue;
        };
        let (Some(folder), Some(name)) = (path.parent(), path.file_name()) else {
            continue;
        };
        let folder = led
            .entry(folder.to_owned())
            .or_insert_with(|| folder.canonicalize().ok());
        let Some(library) = folder.as_ref().and_then(|it| in_ours(&it.join(name))) else {
            continue;
        };
        let target = library.canonicalize().ok();
        named.extend(target.and_then(|target| in_ours(&target)));
        named.insert(library);
    }
    named
}

/// Shows /usr/include with only the compilers' own headers.
fn headers(shown: &mut Options, usr: &Path, records: &Path) {
    let include = usr.join("include");
    let mut names = BTreeSet::new();
    for record in fs::read_dir(records).into_iter().flatten().flatten() {
        // A record's name ends in the version and the release.
        let name = record.file_name();
        let package = name.to_str().and_then(|name| name.rsplitn(3, '-').nth(2));
        if !package.is_some_and(|package| HEADERS.contains(&package)) {
            continue;
        }
        let files = fs::read(record.path().join("files")).unwrap_or_default();
        for line in String::from_utf8_lossy(&files).lines() {
            if let Some(path) = line.strip_prefix("usr/include/")
                && let Some(name) = path.split('/').next().filter(|name| !name.is_empty())
            {
                names.insert(name.to_owned());
            }
        }
    }
    let mut placed = HashSet::new();
    for path in names.iter().map(|name| include.join(name)) {
        if is_folder(&path) {
            shown.show(&path);
        } else {
            shown.place(&path, &mut placed);
        }
    }
}

/// Lays the links beside /usr of a system whose /lib64 leads to `lib64`.
#[cfg(test)]
pub fn lay_places(root: &Path, lib64: &str) -> std::io::Result<()> {
    for (at, to) in [("bin", "usr/bin"), ("lib", "usr/lib"), ("lib64", lib64)] {
        std::os::unix::fs::symlink(to, root.join(at))?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use anyhow::Context as _;
    use jarvis_system::{folder::Private, names::text};
    use serde_json::Value;

    use super::*;

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");

    fn lay(root: &Path, tree: &Value) -> anyhow::Result<()> {
        for (name, kind) in tree.as_object().context("no tree")? {
            let path = root.join(name);
            let kind = kind.as_str().context("no kind")?;
            fs::create_dir_all(path.parent().context("no folder")?)?;
            if kind == "folder" {
                fs::create_dir_all(&path)?;
            } else if let Some(target) = kind.strip_prefix("-> ") {
                std::os::unix::fs::symlink(target, &path)?;
            } else {
                fs::write(&path, kind)?;
            }
        }
        Ok(())
    }

    fn computer(root: &Path) -> Computer {
        Computer {
            usr: root.join("usr"),
            records: root.join("records"),
            extra: vec![],
            rea: Some(root.join("rea")),
        }
    }

    /// `tests/test_webchat_engine_cases.py` holds Python to the same.
    #[test]
    fn only_the_allowed_programs_are_shown_as_in_python() -> anyhow::Result<()> {
        let cases: Value = serde_json::from_str(CASES)?;
        for case in cases["views"].as_array().context("no cases")? {
            let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
            let root = place.path().canonicalize()?;
            lay(&root, &case["tree"])?;
            let at = root.to_str().context("an odd place")?;
            let told = build(&computer(&root));
            let told: Vec<_> = told.iter().map(|it| text(it).replace(at, "")).collect();
            assert_eq!(serde_json::json!(told), case["options"], "{}", case["name"]);
        }
        Ok(())
    }

    /// The files that are shown of a made-up system, for what the loader tells of a program there.
    fn libraries_shown(files: &Value, lib64: &str) -> anyhow::Result<Vec<String>> {
        let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
        let root = place.path().canonicalize()?;
        lay(&root, files)?;
        lay_places(&root, lib64)?;
        let at = root.to_str().context("an odd place")?;
        let of = if lib64 == "usr/lib" {
            ""
        } else {
            "/x86_64-linux-gnu"
        };
        let told = format!(
            "{at}/usr/bin/bash:\n\tlinux-vdso.so.1 (0x7f)\n\tlibc.so.6 => {at}/lib{of}/libc.so.6 (0x7f)\n\t\
             libodd.so => {at}/opt/libodd.so (0x7f)\n\tlibgone.so => not found\n\t{at}/lib64/ld-linux.so.2 (0x7f)\n"
        );
        let named = named(&told, &library_folders(&root.join("usr")));
        Ok(named
            .iter()
            .map(|path| text(path.as_os_str()).replace(at, ""))
            .collect())
    }

    #[test]
    fn a_library_is_shown_where_the_system_has_it() -> anyhow::Result<()> {
        let one = serde_json::json!({
            "usr/lib/libc.so.6": "x", "usr/lib/ld-linux.so.2": "x", "usr/lib/libother.so": "x",
            "usr/lib64": "-> lib", "opt/libodd.so": "x",
        });
        let shown = libraries_shown(&one, "usr/lib")?;
        assert_eq!(shown, ["/usr/lib/ld-linux.so.2", "/usr/lib/libc.so.6"]);

        // The loader has a folder of its own, and is a link to the one among the libraries.
        let kind = "usr/lib/x86_64-linux-gnu";
        let two = serde_json::json!({
            format!("{kind}/libc.so.6"): "x", format!("{kind}/ld-linux.so.2"): "x",
            format!("{kind}/libother.so"): "x", "usr/lib/libother.so": "x", "opt/libodd.so": "x",
            "usr/lib64/ld-linux.so.2": "-> ../lib/x86_64-linux-gnu/ld-linux.so.2",
            "usr/lib64/ld-other.so.2": "x",
        });
        let shown = libraries_shown(&two, "usr/lib64")?;
        let expected = [
            "lib/x86_64-linux-gnu/ld-linux.so.2",
            "lib/x86_64-linux-gnu/libc.so.6",
        ];
        let expected = [&expected[..], &["lib64/ld-linux.so.2"]].concat();
        assert_eq!(
            shown,
            expected
                .iter()
                .map(|it| format!("/usr/{it}"))
                .collect::<Vec<_>>()
        );
        Ok(())
    }

    /// On this computer, whichever way it keeps them.
    #[test]
    fn a_shown_program_has_its_loader_and_libraries() -> anyhow::Result<()> {
        let told = Command::new("/usr/bin/ldd").arg("/usr/bin/bash").output()?;
        let told = String::from_utf8(told.stdout)?;
        let paths = told.split_whitespace().filter(|word| word.starts_with('/'));
        let paths: Vec<_> = paths.map(fs::canonicalize).collect::<Result<_, _>>()?;
        assert!(paths.len() > 1, "{told}");
        let mut shown = Options::default();
        libraries(&mut shown, Path::new("/usr"), &[]);
        for path in paths {
            assert!(shown.0.contains(&path.clone().into()), "{path:?}");
        }
        Ok(())
    }

    #[test]
    fn an_update_gets_a_new_view() -> anyhow::Result<()> {
        let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
        let computer = computer(place.path());
        fs::create_dir_all(computer.usr.join("bin"))?;
        fs::create_dir_all(&computer.records)?;
        let view = View::default();
        let first = view.of(&computer);
        assert!(Arc::ptr_eq(&first, &view.of(&computer)));
        fs::write(computer.usr.join("bin/bash"), "program")?;
        assert_ne!(first, view.of(&computer));

        // Also where the libraries are in folders of their own.
        let folders = ["lib/x86_64-linux-gnu", "lib64"].map(|name| computer.usr.join(name));
        for folder in &folders {
            fs::create_dir_all(folder)?;
        }
        for folder in &folders {
            let before = view.of(&computer);
            assert!(Arc::ptr_eq(&before, &view.of(&computer)));
            fs::File::open(folder)?.set_modified(SystemTime::UNIX_EPOCH)?;
            assert!(!Arc::ptr_eq(&before, &view.of(&computer)), "{folder:?}");
        }
        Ok(())
    }

    /// Writes what is shown of this computer to a file, to be compared with Python's.
    #[test]
    #[ignore = "run by hand, with JARVIS_VIEW naming the file"]
    fn this_computers_view() -> anyhow::Result<()> {
        let options = build(&Computer {
            usr: "/usr".into(),
            records: "/var/lib/pacman/local".into(),
            extra: vec![],
            rea: None,
        });
        let options: Vec<_> = options.iter().map(|it| text(it)).collect();
        fs::write(
            std::env::var_os("JARVIS_VIEW").context("no file")?,
            options.join("\n"),
        )?;
        Ok(())
    }
}
