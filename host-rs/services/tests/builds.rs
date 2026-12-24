//! The cases in `contracts/cases/builds.json`, recorded from Python's `programbuilds.py`: which
//! programs an update gets and how, what it calls and says, and what is left in the checkout.
//!
//! `tests/build_cases.py` puts a case to Python. The site here is the one of
//! `tests/program_site.py`: it stands for GitHub, `curl`, `gh` and Cargo.

#[path = "../../../cli-rs/tests/program/mod.rs"]
mod program;

use std::{
    collections::BTreeMap,
    fs::{self, Permissions},
    io::Write as _,
    os::unix::fs::{PermissionsExt as _, symlink},
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};

use jarvis_program::build::{HOST, digest};
use jarvis_services::{
    Place,
    builds::{self, NoBuild, Supply, Wanted, built_from},
    ways::{Call, Ended, Ways},
};
use jarvis_settings::folders::Folders;
use regex::Regex;
use serde_json::{Map, Value, json};
use sha2::{Digest as _, Sha256};

const NAMES: [&str; 3] = ["jarvis-engine", "jarvis-tools", "jarvis-web"];
const SUMS: &str = "SHA256SUMS";
const ARCHIVE: &str = "jarvis-host-programs-x86_64-linux.tar.zst";

fn text(path: &Path) -> String {
    path.to_str().unwrap().to_owned()
}

fn write(path: &Path, content: &[u8]) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, content).unwrap();
}

/// The sources of three programs. Each `change` makes other ones.
fn write_sources(root: &Path, change: &str) {
    let listed = json!({"programs": NAMES, "left_out": ["cases", "README.md"],
        "sources": ["host-rs/Cargo.toml", "host-rs/web", "cli-rs/engine", "contracts"]});
    for (name, content) in [
        ("contracts/programs.json", &*listed.to_string()),
        ("host-rs/Cargo.toml", "[workspace]\n"),
        ("host-rs/web/main.rs", &format!("// {change}\n")),
        ("host-rs/.gitignore", "target/\n"),
        ("cli-rs/engine/lib.rs", ""),
        ("LICENSE", "a licence"),
    ] {
        write(&root.join(name), content.as_bytes());
    }
}

fn says(name: &str, digest: &str) -> String {
    format!("#!/bin/sh\necho {name} 0.1.0 protocol 1 sources {digest}\n")
}

/// Programs that say they were built from `digest`.
fn write_programs(folder: &Path, digest: &str, names: &[&str]) {
    for name in names {
        let path = folder.join(name);
        fs::create_dir_all(folder).unwrap();
        program::write(&path, says(name, digest).as_bytes(), "755");
    }
}

/// An archive with these files, each with its kind.
fn packed(files: &[(&str, tar::EntryType, &str)]) -> Vec<u8> {
    let mut archive = tar::Builder::new(Vec::new());
    for (name, kind, content) in files {
        let mut header = tar::Header::new_ustar();
        header.set_entry_type(*kind);
        header.set_mode(0o755);
        // By hand, for `tar` itself writes no name that leads elsewhere.
        header.as_old_mut().name[..name.len()].copy_from_slice(name.as_bytes());
        let content = if kind.is_symlink() {
            header.set_link_name(content).unwrap();
            ""
        } else {
            content
        };
        header.set_size(content.len() as u64);
        header.set_cksum();
        archive.append(&header, content.as_bytes()).unwrap();
    }
    let whole = archive.into_inner().unwrap();
    ruzstd::encoding::compress_to_vec(&*whole, ruzstd::encoding::CompressionLevel::Fastest)
}

fn git(root: &Path, args: &[&str]) -> String {
    let done = in_git(root, args);
    assert_eq!(done.code, 0, "{args:?}: {}", done.err);
    done.out.trim().to_owned()
}

fn in_git(root: &Path, args: &[&str]) -> Ended {
    let done = Command::new("git")
        .args([
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.com",
        ])
        .args(args)
        .current_dir(root)
        .env("GIT_CONFIG_GLOBAL", "/dev/null")
        .env("GIT_CONFIG_SYSTEM", "/dev/null")
        .env_remove("GIT_DIR")
        .env_remove("GIT_INDEX_FILE")
        .env_remove("GIT_WORK_TREE")
        .output()
        .unwrap();
    Ended {
        code: done.status.code().unwrap(),
        out: String::from_utf8(done.stdout).unwrap(),
        err: String::from_utf8(done.stderr).unwrap(),
    }
}

/// A published file is served by its address. An attestation is what the made-up `gh` compares with
/// the options it is called with, so an option left out is an attestation accepted wrongly.
#[derive(Default)]
struct Site {
    files: BTreeMap<String, Vec<u8>>,
    calls: Vec<Vec<String>>,
    offline: bool,
    /// Nothing more can be written beside the download once it was checked.
    no_room: bool,
    cargo_code: i32,
    said: Vec<String>,
    warned: Vec<String>,
}

fn option<'a>(args: &'a [String], name: &str) -> &'a str {
    let at = args.iter().position(|arg| arg == name);
    &args[at.unwrap_or_else(|| panic!("{name} is not in {args:?}")) + 1]
}

fn ended(code: i32, out: &str, err: &str) -> Ended {
    Ended {
        code,
        out: out.into(),
        err: err.into(),
    }
}

impl Site {
    fn publish(&mut self, digest: &str, attested: Option<&Value>) {
        let programs = NAMES.map(|name| (name, tar::EntryType::Regular, says(name, digest)));
        let mut files: Vec<_> = programs
            .iter()
            .map(|(name, kind, content)| (*name, *kind, &**content))
            .collect();
        files.push(("LICENSE", tar::EntryType::Regular, "a licence"));
        self.publish_archive(digest, packed(&files), attested);
    }

    fn publish_archive(&mut self, digest: &str, whole: Vec<u8>, attested: Option<&Value>) {
        let mut says = json!({
            "--repo": "NecturaLabs/Jarvis",
            "--cert-identity": "https://github.com/NecturaLabs/Jarvis/.github/workflows/publish-host-programs.yml@refs/heads/dev",
            "--source-ref": "refs/heads/dev",
            "size": whole.len(),
        });
        for (name, value) in attested.and_then(Value::as_object).into_iter().flatten() {
            says[name] = value.clone();
        }
        let sum = sha256(&whole);
        let tag = builds::tag(digest);
        for (end, content) in [
            ("", whole),
            (".sha256", format!("{sum}  {ARCHIVE}\n").into_bytes()),
            (".sigstore.json", says.to_string().into_bytes()),
        ] {
            self.files.insert(format!("{tag}/{ARCHIVE}{end}"), content);
        }
    }

    fn curl(&self, args: &[String]) -> Ended {
        assert_eq!(args[1], "--disable");
        assert_eq!(option(args, "--proto-redir"), "=https");
        if self.offline {
            return ended(6, "000", "curl: (6) Could not resolve host: github.com");
        }
        let start = "https://github.com/NecturaLabs/Jarvis/releases/download/";
        let name = args.last().unwrap().strip_prefix(start).unwrap();
        let Some(found) = self.files.get(name) else {
            return ended(22, "404", "curl: (22) error: 404");
        };
        fs::write(option(args, "--output"), found).unwrap();
        ended(0, "200", "")
    }

    fn gh(&self, args: &[String]) -> Ended {
        assert_eq!(args[1..3], ["attestation", "verify"]);
        assert!(args.iter().any(|arg| arg == "--deny-self-hosted-runners"));
        let attested = fs::read(option(args, "--bundle")).unwrap();
        let attested: Map<String, Value> = serde_json::from_slice(&attested).unwrap();
        let right = attested.iter().all(|(name, value)| match name.as_str() {
            "size" => *value == fs::metadata(&args[3]).unwrap().len(),
            name => value == option(args, name),
        });
        if self.no_room {
            let work = Path::new(&args[3]).ancestors().nth(2).unwrap();
            fs::set_permissions(work, Permissions::from_mode(0o500)).unwrap();
        }
        match right {
            true => ended(0, "", ""),
            false => ended(1, "", "Error: verifying\nexpected another source\n"),
        }
    }

    fn cargo(&self, args: &[String]) -> Ended {
        if self.cargo_code != 0 {
            return ended(self.cargo_code, "", "error: it does not compile\n");
        }
        let manifest = Path::new(option(args, "--manifest-path"));
        let made = digest(manifest.ancestors().nth(2).unwrap(), &HOST).unwrap();
        let target = Path::new(option(args, "--target-dir"));
        write_programs(&target.join("release"), &made, &NAMES);
        ended(0, "", "")
    }
}

impl Ways for Site {
    fn run(&mut self, call: &Call<'_>) -> Result<Ended, String> {
        let args = call.args;
        if args[0] == "git" {
            let args: Vec<_> = args[1..].iter().map(String::as_str).collect();
            return Ok(in_git(call.within, &args));
        }
        self.calls.push(args.to_vec());
        let program = if args[0] == "nice" {
            &args[3]
        } else {
            &args[0]
        };
        Ok(match Path::new(program).file_name().unwrap().to_str() {
            Some("curl") => self.curl(args),
            Some("gh") => self.gh(args),
            Some("cargo") => self.cargo(args),
            other => panic!("{other:?} is called"),
        })
    }
}

impl Supply for Site {
    fn say(&mut self, line: &str) {
        self.said.push(line.into());
    }

    fn warn(&mut self, line: &str) {
        self.warned.push(line.into());
    }
}

/// The checkout of one case, and what it has around it.
struct Computer<'a> {
    case: &'a Value,
    root: PathBuf,
    tools: PathBuf,
    place: Place,
    site: Site,
    commits: BTreeMap<&'static str, String>,
    digests: BTreeMap<&'static str, String>,
}

impl<'a> Computer<'a> {
    fn new(folder: &Path, case: &'a Value) -> Self {
        let (root, tools) = (folder.join("checkout"), folder.join("tools"));
        let home = folder.join("home");
        let folders = Folders {
            config: home.join(".config"),
            state: home.join(".local/state"),
            data: home.join(".local/share"),
            home,
        };
        let mut place = Place::new(&folders, false, &root.join(".venv/bin/python")).unwrap();
        place.search = tools.clone().into();
        fs::create_dir_all(&root).unwrap();
        fs::create_dir_all(&tools).unwrap();
        let has = case.get("has").cloned().unwrap_or(json!(["curl", "gh"]));
        for name in has.as_array().unwrap() {
            let path = tools.join(name.as_str().unwrap());
            fs::write(&path, "").unwrap();
            fs::set_permissions(path, Permissions::from_mode(0o755)).unwrap();
        }
        let digests = [("none", String::new()), ("other", "0".repeat(64))];
        let mut made = Self {
            case,
            root,
            tools,
            place,
            site: Site::default(),
            commits: BTreeMap::new(),
            digests: digests.into(),
        };
        git(&made.root, &["init", "--initial-branch=dev"]);
        for name in ["first", "second"] {
            write_sources(&made.root, name);
            let files = ["add", "contracts", "host-rs", "cli-rs", "LICENSE"];
            git(&made.root, &files);
            git(&made.root, &["commit", "-m", name]);
            let now = digest(&made.root, &HOST).unwrap();
            made.site.publish(&now, case["attested"].get(name));
            made.digests.insert(name, now);
            let commit = git(&made.root, &["rev-parse", "HEAD"]);
            made.commits.insert(name, commit);
        }
        made.prepare();
        made
    }

    fn target(&self) -> PathBuf {
        self.root.join("host-rs/target")
    }

    /// Brings the checkout to the first commit and its programs, then changes the site.
    fn prepare(&mut self) {
        git(&self.root, &["reset", "--keep", &self.commits["first"]]);
        let (target, first) = (self.target(), self.digests["first"].clone());
        match self.case["runs"].as_str().unwrap_or("published") {
            "published" => {
                write_programs(&target.join("programs").join(&first), &first, &NAMES);
                builds::put_in_use(&self.root, &first, None).unwrap();
            }
            "cargo" => write_programs(&target.join("release"), &first, &NAMES),
            _ => {}
        }
        for (name, programs) in self.case["kept"].as_object().into_iter().flatten() {
            let digest = &self.digests[&**name];
            let programs = programs.as_array().unwrap().iter();
            let programs: Vec<_> = programs.map(|name| name.as_str().unwrap()).collect();
            write_programs(&target.join("programs").join(digest), digest, &programs);
        }
        for name in self.case["folders"].as_array().into_iter().flatten() {
            fs::create_dir_all(target.join(name.as_str().unwrap())).unwrap();
        }
        let tag = builds::tag(&self.digests["second"]);
        match self.case["site"].as_str() {
            Some("cut") => {
                let archive = self.site.files.get_mut(&format!("{tag}/{ARCHIVE}"));
                archive.unwrap().pop();
            }
            Some("empty") => self.site.files.clear(),
            Some("swapped") => {
                let old = builds::tag(&first);
                for (name, content) in self.site.files.clone() {
                    if let Some(name) = name.strip_prefix(&old) {
                        self.site.files.insert(format!("{tag}{name}"), content);
                    }
                }
            }
            Some("offline") => self.site.offline = true,
            _ => {}
        }
        self.site.cargo_code = self.case["cargo_code"].as_i64().unwrap_or(0) as i32;
    }

    /// Does one step and returns what came of it: a digest, nothing, or the reason why not.
    fn step(&mut self, step: &Value) -> Value {
        let step = step.as_array().unwrap().iter();
        let step: Vec<_> = step.map(|word| word.as_str().unwrap()).collect();
        let some = |digest: Option<String>| json!(digest.unwrap_or_default());
        let done = match step.as_slice() {
            ["obtain", revision] => {
                let mut wanted = Wanted::new(&self.place);
                wanted.machine = self.case["machine"].as_str().unwrap_or("x86_64");
                wanted.compiles = self.case["compiles"].as_bool().unwrap_or(true);
                if let Some(time) = self.case["published_s"].as_f64() {
                    wanted.published = Duration::from_secs_f64(time);
                }
                let revision = &self.commits[revision];
                let had = wanted.obtain(&self.root, revision, &mut self.site);
                had.map(|digest| json!(digest))
            }
            ["save"] => builds::save(&self.root).map(some),
            ["in use"] => Ok(some(builds::in_use(&self.root))),
            ["at", revision] => {
                git(&self.root, &["reset", "--keep", &self.commits[revision]]);
                Ok(Value::Null)
            }
            ["use", digest, before] => {
                let before = Some(&*self.digests[before]).filter(|digest| !digest.is_empty());
                let done = builds::put_in_use(&self.root, &self.digests[digest], before);
                done.map(|()| Value::Null)
            }
            ["damaged"] => Ok(json!(match builds::damaged(&self.root) {
                true => "yes",
                false => "no",
            })),
            ["damage", program] => {
                let path = self.target().join("release").join(program);
                let mut open = fs::OpenOptions::new().append(true).open(path).unwrap();
                open.write_all(b"#").unwrap();
                Ok(Value::Null)
            }
            ["without sums", digest] => {
                let build = self.target().join("programs").join(&self.digests[digest]);
                fs::remove_file(build.join(SUMS)).unwrap();
                Ok(Value::Null)
            }
            ["note sums"] => builds::note_sums(&self.root).map(|()| Value::Null),
            ["without a list"] => {
                git(&self.root, &["rm", "-q", "contracts/programs.json"]);
                git(&self.root, &["commit", "-m", "no list"]);
                let commit = git(&self.root, &["rev-parse", "HEAD"]);
                self.commits.insert("unlisted", commit);
                Ok(Value::Null)
            }
            other => panic!("{other:?}"),
        };
        done.unwrap_or_else(|why| {
            let kind = match why {
                NoBuild::Refused(_) => "RefusedError",
                _ => "BuildError",
            };
            json!(format!("{kind}: {why}"))
        })
    }

    /// Notes what is below `folder`, each program with what it says, and a file of sums with the
    /// names of the programs it is right about.
    fn left(&self, folder: &Path, found: &mut Vec<String>) {
        if !folder.exists() {
            return;
        }
        for entry in fs::read_dir(folder).unwrap() {
            let path = entry.unwrap().path();
            let mut name = text(path.strip_prefix(self.target()).unwrap());
            if let Ok(to) = fs::read_link(&path) {
                name += &format!(" -> {}", to.display());
            } else if path.is_dir() {
                name += "/";
                self.left(&path, found);
            }
            if path.file_name().unwrap() == SUMS {
                name += &format!(" = {}", right(&path).join("|"));
            }
            if NAMES.contains(&path.file_name().unwrap().to_str().unwrap()) {
                name += &format!(" = {}", built_from(&path).unwrap_or_default());
            }
            found.push(name);
        }
    }

    /// `found` with names for what differs from run to run.
    fn masked(&self, found: &Value) -> Value {
        let mut whole = found.to_string();
        for name in ["first", "second"] {
            let digest = &self.digests[name];
            for (part, shown) in [
                (&**digest, name.to_owned()),
                (&digest[..16], format!("{name}:16")),
                (&digest[..12], format!("{name}:12")),
            ] {
                whole = whole.replace(part, &format!("{{{shown}}}"));
            }
        }
        for (name, commit) in &self.commits {
            whole = whole.replace(commit, &format!("{{commit {name}}}"));
        }
        let whole = whole
            .replace(&text(&self.root), "{root}")
            .replace(&text(&self.tools), "{tools}");
        let work = Regex::new(r#"/update-[^/"]+"#).unwrap();
        serde_json::from_str(&work.replace_all(&whole, "/update-*")).unwrap()
    }
}

/// The programs of which these sums say what they are now.
fn right(sums: &Path) -> Vec<String> {
    let mut right = Vec::new();
    for line in fs::read_to_string(sums).unwrap().lines() {
        let (said, name) = line.split_once("  ").unwrap();
        if said == sha256(&fs::read(sums.with_file_name(name)).unwrap()) {
            right.push(name.to_owned());
        }
    }
    right.sort();
    right
}

fn sha256(content: &[u8]) -> String {
    let sum = Sha256::digest(content);
    sum.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// The options with the time that is left, which differs a little.
fn without_times(mut args: Vec<String>) -> Vec<String> {
    for at in 1..args.len() {
        if ["--max-time", "--retry-max-time"].contains(&&*args[at - 1]) {
            let time: u32 = args[at].parse().unwrap();
            assert!((1..=900).contains(&time));
            args[at] = "…".into();
        }
    }
    args
}

fn answer(folder: &Path, case: &Value) -> Value {
    let mut computer = Computer::new(folder, case);
    let steps = case["does"].as_array().unwrap();
    let answers: Vec<_> = steps.iter().map(|step| computer.step(step)).collect();
    let mut left = Vec::new();
    computer.left(&computer.target(), &mut left);
    left.sort();
    let site = &mut computer.site;
    let calls = std::mem::take(&mut site.calls);
    let calls: Vec<_> = calls.into_iter().map(without_times).collect();
    let found = json!({"answers": answers, "calls": calls, "said": site.said,
        "warned": site.warned, "left": left});
    computer.masked(&found)
}

/// Archives that Jarvis's workflow vouched for and that are still not used.
fn unusable_archives(folder: &Path) {
    use tar::EntryType::{Regular, Symlink};
    let case = json!({"does": []});
    let mut computer = Computer::new(folder, &case);
    let second = computer.digests["second"].clone();
    let good = NAMES.map(|name| says(name, &second));
    let good = [0, 1, 2].map(|at| (NAMES[at], Regular, &*good[at]));
    let with = |at: usize, file| {
        let mut files = good.to_vec();
        files[at] = file;
        files
    };
    let mut twice = good.to_vec();
    twice.push(good[0]);
    let mut nested = good.to_vec();
    nested.push(("../outside", Regular, "x"));
    for (files, why) in [
        (
            with(0, (NAMES[0], Symlink, "/bin/sh")),
            "no usable jarvis-engine",
        ),
        (twice, "no usable jarvis-engine"),
        (good[..2].to_vec(), "could not be unpacked"),
        (
            with(1, (NAMES[1], Regular, "#!/bin/sh\nexit 1\n")),
            "not one of these sources",
        ),
    ] {
        computer.site.publish_archive(&second, packed(&files), None);
        let said = computer.step(&json!(["obtain", "second"])).to_string();
        assert!(said.contains(why), "{said}");
        assert_eq!(
            fs::read_dir(computer.target().join("programs"))
                .unwrap()
                .count(),
            2
        );
    }
    // What is no program of the list is passed over, wherever it leads.
    computer
        .site
        .publish_archive(&second, packed(&nested), None);
    assert_eq!(computer.step(&json!(["obtain", "second"])), second);
    assert!(!computer.root.join("host-rs/outside").exists());
}

/// Sources with a link in them that leads elsewhere.
fn links_in_the_sources(folder: &Path) {
    for (at, (to, allowed)) in [
        ("main.rs", true),
        ("../../LICENSE-not-there", true),
        ("nowhere", true),
        ("/etc/hostname", false),
        ("../../../../../tools", false),
        ("../../../nowhere", false),
    ]
    .into_iter()
    .enumerate()
    {
        let case = json!({"does": []});
        let mut computer = Computer::new(&folder.join(at.to_string()), &case);
        // The digest passes over a name with a dot, so a link to nothing does not stop it.
        symlink(to, computer.root.join("host-rs/web/.link")).unwrap();
        git(&computer.root, &["add", "host-rs"]);
        git(&computer.root, &["commit", "-m", "link"]);
        let commit = git(&computer.root, &["rev-parse", "HEAD"]);
        computer.commits.insert("second", commit);
        let said = computer.step(&json!(["obtain", "second"])).to_string();
        assert_eq!(
            said.contains("leads out of the sources"),
            !allowed,
            "{to}: {said}"
        );
    }
}

/// A disk that takes nothing more would not take what Cargo builds either.
fn a_folder_that_cannot_be_written(folder: &Path) {
    let case = json!({"does": [], "has": ["curl", "gh", "cargo"]});
    let mut computer = Computer::new(folder, &case);
    let shut = |mode: u32, path: &Path| {
        fs::set_permissions(path, Permissions::from_mode(mode)).unwrap();
    };
    let programs = computer.target().join("programs");
    shut(0o500, &programs);
    let said = computer.step(&json!(["obtain", "second"])).to_string();
    shut(0o700, &programs);
    assert!(said.contains("could not be put in place"), "{said}");
    assert!(computer.site.calls.iter().all(|args| args[0] != "nice"));

    // While the download is written, which is where Cargo would come in.
    computer.site.calls.clear();
    computer.site.no_room = true;
    let said = computer.step(&json!(["obtain", "second"])).to_string();
    assert!(said.contains("could not be put in place"), "{said}");
    assert!(computer.site.calls.iter().all(|args| args[0] != "nice"));
}

/// All in one test: a script that was just written cannot be run while another thread starts a
/// program, which has the script's file open for a moment.
#[test]
fn builds_are_had_and_used_as_recorded() {
    let cases = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/cases/builds.json");
    let cases: Value = serde_json::from_slice(&fs::read(cases).unwrap()).unwrap();
    let folder = tempfile::tempdir().unwrap();
    for (at, case) in cases["cases"].as_array().unwrap().iter().enumerate() {
        let found = answer(&folder.path().join(at.to_string()), case);
        assert_eq!(found, case["gives"], "{}", case["about"]);
    }
    a_folder_that_cannot_be_written(&folder.path().join("full"));
    unusable_archives(&folder.path().join("archives"));
    links_in_the_sources(&folder.path().join("links"));
}
