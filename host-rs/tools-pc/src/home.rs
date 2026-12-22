//! A made-up home folder for the tests in this crate.
#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    env, fs,
    ops::Deref,
    path::{Path, PathBuf},
};

use jarvis_system::folder::Private;
use serde_json::{Value, json};

use crate::{files::Files, path::real, read};

/// Its files may be read and written below `Documents`, where `Jarvis` is the workspace.
pub struct Home {
    pub files: Files,
    root: Private,
}

impl Home {
    pub fn new() -> Self {
        let root = Private::new(&env::temp_dir(), "jarvis-tools-pc-").unwrap();
        let home = real(root.path());
        let documents = home.join("Documents");
        let workspace = documents.join("Jarvis");
        fs::create_dir_all(&workspace).unwrap();
        let boundary = json!({
            "home": home,
            "read_roots": [documents],
            "write_roots": [documents, workspace],
            "deny": [],
            "deny_paths": [],
            "protected": [],
            "hidden_allow": [],
            "workspace": workspace,
            "workspace_given": workspace,
            "opens_every_name": false,
        });
        let files = read(json!({"boundary": boundary, "room": 4000})).unwrap();
        Self { files, root }
    }

    /// The folder that may be used, or something in it.
    pub fn at(&self, below: &str) -> PathBuf {
        real(self.root.path()).join("Documents").join(below)
    }

    /// Writes a file, in folders that are made for it.
    pub fn put(&self, below: &str, content: &str) -> PathBuf {
        let path = self.at(below);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(&path, content).unwrap();
        path
    }

    /// Puts a link in the place of a folder, to one that may not be used.
    pub fn swap(&self, below: &str) -> PathBuf {
        let away = real(self.root.path()).join("private");
        fs::create_dir_all(&away).unwrap();
        fs::write(away.join("a.md"), "secret needle\n").unwrap();
        let path = self.at(below);
        fs::rename(&path, path.with_extension("away")).unwrap();
        std::os::unix::fs::symlink(&away, &path).unwrap();
        away
    }
}

impl Deref for Home {
    type Target = Files;

    fn deref(&self) -> &Files {
        &self.files
    }
}

/// The arguments of a call.
pub fn asked<T: serde::de::DeserializeOwned>(args: Value) -> T {
    read(args).unwrap()
}

pub fn names(folder: &Path) -> Vec<String> {
    let all = fs::read_dir(folder).unwrap();
    let mut names: Vec<_> = all
        .map(|entry| entry.unwrap().file_name().into_string().unwrap())
        .collect();
    names.sort();
    names
}
