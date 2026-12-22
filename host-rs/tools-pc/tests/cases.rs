//! What is judged of commands and paths, from the cases Python is held to as well
//! (`contracts/cases/serious.json` and `pc_files.json`, `tests/test_pc_cases.py`).

#![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::symlink,
    path::{Path, PathBuf},
};

use jarvis_tools_pc::{
    boundary::Boundary,
    failed::Failed,
    names::{Pattern, folded},
    pattern::Matcher,
    serious::serious_command,
};
use serde::Deserialize;
use serde_json::{Value, json};

fn cases<T: for<'a> Deserialize<'a>>(name: &str) -> T {
    let folder = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../contracts/cases");
    serde_json::from_slice(&fs::read(folder.join(name)).unwrap()).unwrap()
}

#[derive(Deserialize)]
struct Commands {
    commands: BTreeMap<String, String>,
}

#[derive(Deserialize)]
struct Files {
    folded: Vec<(String, String)>,
    names: Vec<(String, String, bool)>,
    tree: Vec<Vec<String>>,
    boundaries: Vec<Case>,
}

#[derive(Deserialize)]
struct Case {
    about: String,
    boundary: Value,
    asks: Vec<Ask>,
    unserved: Vec<(String, bool)>,
}

#[derive(Deserialize)]
struct Ask {
    path: String,
    read: Value,
    list: Value,
    write: Value,
}

#[test]
fn commands_are_judged_as_the_cases_say() {
    let cases: Commands = cases("serious.json");
    let read = cases.commands.keys().map(|command| {
        let why = serious_command(command).unwrap_or_default();
        (command.clone(), why.to_owned())
    });
    assert_eq!(read.collect::<BTreeMap<_, _>>(), cases.commands);
}

#[test]
fn names_match_as_the_cases_say() {
    let cases: Files = cases("pc_files.json");
    for (text, small) in cases.folded {
        assert_eq!(folded(&text), small);
    }
    for (pattern, name, matches) in cases.names {
        let found = Pattern::new(&pattern).matches(&name);
        assert_eq!(found, matches, "{pattern:?} and {name:?}");
    }
}

/// The folders and links that the cases are about, removed at the end.
struct Root(PathBuf);

impl Root {
    fn new(tree: &[Vec<String>]) -> Self {
        let name = format!("jarvis-tools-pc-{}", std::process::id());
        let root = fs::canonicalize(std::env::temp_dir()).unwrap().join(name);
        fs::create_dir(&root).unwrap();
        let root = Self(root);
        for entry in tree {
            let place = root.0.join(&entry[1]);
            fs::create_dir_all(place.parent().unwrap()).unwrap();
            match entry[0].as_str() {
                "folder" => fs::create_dir_all(place).unwrap(),
                "file" => fs::write(place, "x\n").unwrap(),
                _ => symlink(root.filled(&entry[2]), place).unwrap(),
            }
        }
        root
    }

    fn filled(&self, text: &str) -> String {
        text.replace("<root>", self.0.to_str().unwrap())
    }

    fn bare(&self, text: &str) -> String {
        text.replace(self.0.to_str().unwrap(), "<root>")
    }

    fn said(&self, answer: Result<PathBuf, Failed>) -> Value {
        match answer {
            Ok(path) => json!({ "path": self.bare(path.to_str().unwrap()) }),
            Err(failed) => {
                let text = self.bare(&failed.text);
                let mut said = json!({ "kind": failed.kind, "text": text });
                if !failed.note.is_empty() {
                    said["note"] = failed.note.into();
                }
                said
            }
        }
    }
}

impl Drop for Root {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn paths_are_judged_as_the_cases_say() {
    let cases: Files = cases("pc_files.json");
    let root = Root::new(&cases.tree);
    for case in cases.boundaries {
        let given = root.filled(&case.boundary.to_string());
        let boundary: Boundary = serde_json::from_str(&given).unwrap();
        for ask in case.asks {
            let path = root.filled(&ask.path);
            let about = format!("{}: {path}", case.about);
            assert_eq!(
                root.said(boundary.readable(&path, false)),
                ask.read,
                "{about}"
            );
            assert_eq!(
                root.said(boundary.readable(&path, true)),
                ask.list,
                "{about}"
            );
            assert_eq!(root.said(boundary.writable(&path)), ask.write, "{about}");
        }
        for (path, unserved) in case.unserved {
            let path = root.filled(&path);
            assert_eq!(boundary.is_unserved(path.as_ref()), unserved, "{path}");
        }
    }
}

/// One that said nothing of what to keep shut would open it.
#[test]
fn a_boundary_with_a_part_missing_or_misspelled_is_none() {
    let whole = json!({
        "home": "/home/me",
        "read_roots": ["/"],
        "write_roots": [],
        "deny": ["diary*"],
        "deny_paths": [],
        "protected": ["/shut"],
        "hidden_allow": [],
        "workspace": null,
        "workspace_given": null,
        "opens_every_name": false,
    });
    let read = |given: &Value| serde_json::from_value::<Boundary>(given.clone());
    assert!(read(&whole).is_ok());
    for part in [
        "read_roots",
        "write_roots",
        "deny",
        "deny_paths",
        "protected",
        "hidden_allow",
        "workspace",
        "workspace_given",
        "opens_every_name",
    ] {
        let mut without = whole.clone();
        let was = without.as_object_mut().unwrap().remove(part).unwrap();
        assert!(read(&without).is_err(), "{part}");
        without[format!("{part}s")] = was;
        assert!(read(&without).is_err(), "{part}s");
    }
    let mut more = whole;
    more["denied"] = json!([]);
    assert!(read(&more).is_err());
}

#[test]
fn a_costly_repeat_does_not_hide_behind_a_comment_or_an_open_count() {
    for costly in [
        "(a+(?#\\)))+$",
        "(?x)(a+)#\\\n[\n+$",
        "(a+){,}$",
        "(a+)(?#again)+",
    ] {
        assert!(Matcher::new(costly, false).is_err(), "{costly}");
    }
    assert!(Matcher::new("(?x)a # b\\", false).is_err()); // nothing stands behind the backslash
    for cheap in ["((?#c)a|(?#d)b)+", "a{,}b", "(a+)(?#+\\)+)b", "a{}"] {
        assert!(Matcher::new(cheap, false).is_ok(), "{cheap}");
    }
}
