//! For build scripts: which sources a program is built from, so that Python can tell an old build.

use std::{
    collections::BTreeMap,
    fs, io,
    path::{Path, PathBuf},
};

use sha2::{Digest as _, Sha256};

/// What the programs of `host-rs/` are built from, seen from the checkout. As `HOST` in
/// `jarvis_host/hostprogram.py`. The workspace is named by its members, because Cargo watches a whole
/// folder or none of it, and this one also holds the build.
pub const HOST: [&str; 9] = [
    "host-rs/Cargo.lock",
    "host-rs/Cargo.toml",
    "host-rs/program",
    "host-rs/tools",
    "host-rs/tools-web",
    "host-rs/web",
    "cli-rs/Cargo.toml",
    "cli-rs/contracts",
    "contracts",
];

/// What `jarvis-engine` is built from. As `ENGINE` in the same file.
pub const ENGINE: [&str; 9] = [
    "cli-rs/Cargo.lock",
    "cli-rs/Cargo.toml",
    "cli-rs/contracts",
    "cli-rs/engine",
    "cli-rs/local",
    "cli-rs/process",
    "cli-rs/secrets",
    "host-rs/program",
    "contracts",
];

/// Names below a folder that no program is built from.
const LEFT_OUT: [&str; 6] = ["README.md", "cases", "dist", "examples", "target", "tests"];

/// The files of a program and the folders they are in.
#[derive(Default)]
struct Sources {
    files: BTreeMap<String, PathBuf>,
    folders: Vec<PathBuf>,
}

impl Sources {
    fn find(checkout: &Path, roots: &[&str]) -> io::Result<Self> {
        let mut found = Self::default();
        for root in roots {
            found.add(checkout.join(root), (*root).to_owned())?;
        }
        Ok(found)
    }

    fn add(&mut self, path: PathBuf, name: String) -> io::Result<()> {
        if !path.is_dir() {
            self.files.insert(name, path);
            return Ok(());
        }
        for entry in fs::read_dir(&path)? {
            let entry = entry?;
            let last = entry.file_name().into_string().map_err(|_| {
                io::Error::other(format!("a name in {} is not text", path.display()))
            })?;
            if !last.starts_with('.') && !LEFT_OUT.contains(&last.as_str()) {
                self.add(entry.path(), format!("{name}/{last}"))?;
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

/// The digest of the files under `roots`, which are seen from `checkout`.
pub fn digest(checkout: &Path, roots: &[&str]) -> io::Result<String> {
    Sources::find(checkout, roots)?.digest()
}

/// Gives the program `JARVIS_SOURCES` to compile in, and has Cargo build it again when a source
/// changes, comes or goes. A build script calls this with where the checkout is.
pub fn name_sources(checkout: &Path, roots: &[&str]) -> io::Result<()> {
    let sources = Sources::find(checkout, roots)?;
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
        let case: serde_json::Value = serde_json::from_slice(&fs::read(cases).unwrap()).unwrap();
        let checkout = std::env::temp_dir().join(format!("jarvis-sources-{}", std::process::id()));
        for (name, content) in case["files"].as_object().unwrap() {
            let path = checkout.join(name);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(path, content.as_str().unwrap()).unwrap();
        }
        let roots: Vec<&str> = case["roots"]
            .as_array()
            .unwrap()
            .iter()
            .map(|root| root.as_str().unwrap())
            .collect();
        let found = digest(&checkout, &roots);
        fs::remove_dir_all(&checkout).unwrap();
        assert_eq!(found.unwrap(), case["digest"].as_str().unwrap());
    }
}
