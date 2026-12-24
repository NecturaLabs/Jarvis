//! For build scripts: which sources a program is built from, so that Python can tell an old build.

use std::{
    collections::BTreeMap,
    env, fs, io,
    path::{Component, Path, PathBuf},
};

use serde_json::Value;
use sha2::{Digest as _, Sha256};

/// A file of the checkout that says what programs are built from, and which names below that are
/// left out.
pub struct List(&'static str);

/// The programs of `host-rs/`. `jarvis_host/hostprogram.py` reads this list too. It names the workspace
/// by its members, because Cargo watches a whole folder or none of it, and `host-rs/` also holds the
/// build.
pub const HOST: List = List("contracts/programs.json");

impl List {
    /// The file, seen from the checkout.
    pub fn name(&self) -> &'static str {
        self.0
    }

    /// The names under `key` in this file of `checkout`.
    fn names(&self, checkout: &Path, key: &str) -> io::Result<Vec<String>> {
        let said: Value = serde_json::from_slice(&fs::read(checkout.join(self.0))?)?;
        let names = said[key].as_array().and_then(|names| {
            let names = names.iter().map(|name| name.as_str().map(str::to_owned));
            names.collect()
        });
        names.ok_or_else(|| io::Error::other(format!("{} has no names at {key}", self.0)))
    }

    /// The names become paths, and an update reads the list before it is the checkout's.
    fn leads_out(&self) -> io::Error {
        io::Error::other(format!("{} leads out of the checkout", self.0))
    }
}

/// The files of a program and the folders they are in.
#[derive(Default)]
struct Sources {
    files: BTreeMap<String, PathBuf>,
    folders: Vec<PathBuf>,
}

impl Sources {
    fn find(checkout: &Path, list: &List) -> io::Result<Self> {
        let left_out = list.names(checkout, "left_out")?;
        let mut found = Self::default();
        let sources = list.names(checkout, "sources")?;
        let below = |part| matches!(part, Component::Normal(_) | Component::CurDir);
        if !sources
            .iter()
            .all(|name| Path::new(name).components().all(below))
        {
            return Err(list.leads_out());
        }
        for source in sources {
            found.add(checkout.join(&source), source, &left_out)?;
        }
        Ok(found)
    }

    fn add(&mut self, path: PathBuf, name: String, left_out: &[String]) -> io::Result<()> {
        if !path.is_dir() {
            self.files.insert(name, path);
            return Ok(());
        }
        for entry in fs::read_dir(&path)? {
            let entry = entry?;
            let last = entry.file_name().into_string().map_err(|_| {
                io::Error::other(format!("a name in {} is not text", path.display()))
            })?;
            if !last.starts_with('.') && !left_out.contains(&last) {
                self.add(entry.path(), format!("{name}/{last}"), left_out)?;
            }
        }
        self.folders.push(path);
        Ok(())
    }

    fn digest(&self) -> io::Result<String> {
        let mut digest = Sha256::new();
        for (name, path) in &self.files {
            let content = fs::read(path)?;
            digest.update(format!("{name}\0{}\0", content.len()));
            digest.update(content);
        }
        let bytes = digest.finalize();
        Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
    }
}

/// The names of the programs that `checkout` builds.
pub fn programs(checkout: &Path, list: &List) -> io::Result<Vec<String>> {
    let names = list.names(checkout, "programs")?;
    let plain = |name: &String| Path::new(name).file_name() == Some(name.as_ref());
    if !names.iter().all(plain) {
        return Err(list.leads_out());
    }
    Ok(names)
}

/// The digest of the sources that `list` names, seen from `checkout`.
pub fn digest(checkout: &Path, list: &List) -> io::Result<String> {
    Sources::find(checkout, list)?.digest()
}

/// Gives the program `JARVIS_SOURCES` to compile in, and has Cargo build it again when a source
/// changes, comes or goes. A build script of a crate in `host-rs/` calls this.
pub fn name_sources(list: &List) -> io::Result<()> {
    // Asked at run time: checkouts that share a build folder share the build script, too.
    let here = env::var_os("CARGO_MANIFEST_DIR").ok_or(io::ErrorKind::NotFound)?;
    let sources = Sources::find(&Path::new(&here).join("../.."), list)?;
    for path in sources.files.values() {
        println!("cargo::rerun-if-changed={}", path.display());
    }
    for folder in &sources.folders {
        println!("cargo::rerun-if-changed={}", folder.display());
    }
    println!("cargo::rustc-env=JARVIS_SOURCES={}", sources.digest()?);
    Ok(())
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use super::*;

    /// Python works out the same (`tests/test_hostprogram.py`).
    #[test]
    fn a_digest_is_the_one_python_works_out() {
        let cases =
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/cases/sources.json");
        let case: Value = serde_json::from_slice(&fs::read(cases).unwrap()).unwrap();
        let checkout = std::env::temp_dir().join(format!("jarvis-sources-{}", std::process::id()));
        for (name, content) in case["files"].as_object().unwrap() {
            let path = checkout.join(name);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, content.as_str().unwrap()).unwrap();
        }
        let found = digest(&checkout, &HOST);
        fs::remove_dir_all(&checkout).unwrap();
        assert_eq!(found.unwrap(), case["digest"].as_str().unwrap());
    }

    #[test]
    fn a_list_that_leads_out_of_the_checkout_is_not_read() {
        let checkout = tempfile::tempdir().unwrap();
        fs::create_dir(checkout.path().join("contracts")).unwrap();
        fs::create_dir(checkout.path().join("web")).unwrap();
        let read = |program: &str, source: &str| {
            let list = serde_json::json!({"programs": ["jarvis-web", program],
                "sources": ["web", source], "left_out": []});
            fs::write(checkout.path().join(HOST.0), list.to_string()).unwrap();
            let named = programs(checkout.path(), &HOST);
            (named.is_ok(), digest(checkout.path(), &HOST).is_ok())
        };
        assert_eq!(
            read("jarvis-tools", "contracts/programs.json"),
            (true, true)
        );
        for outside in ["../jarvis-web", "/bin/sh", ".."] {
            assert_eq!(read(outside, "web"), (false, true), "{outside}");
            assert_eq!(read("jarvis-tools", outside), (true, false), "{outside}");
        }
        for program in ["", ".", "web/", "a/b"] {
            assert_eq!(read(program, "web"), (false, true), "{program}");
        }
    }
}
