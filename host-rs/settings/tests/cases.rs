//! The cases in `contracts/cases/settings.json`, which Python's reader answers the same way.

use std::{
    ffi::OsStr,
    fs,
    os::unix::{ffi::OsStrExt as _, fs::symlink},
    path::Path,
};

use jarvis_settings::{
    Settings,
    definition::{DEFINITION, Kind, Node},
    folders::Folders,
    parse, write,
};
use serde_json::{Map, Value};

fn cases(kind: &str) -> Vec<Value> {
    let text = include_str!("../../../contracts/cases/settings.json");
    let mut cases: Value = serde_json::from_str(text).unwrap();
    serde_json::from_value(cases[kind].take()).unwrap()
}

fn folders(home: &Path) -> Folders {
    Folders {
        home: home.to_owned(),
        config: home.join(".config"),
        state: home.join(".local/state"),
        data: home.join(".local/share"),
    }
}

/// `values` without what is the same in `usual`.
fn other_than(usual: &Map<String, Value>, values: &Map<String, Value>) -> Map<String, Value> {
    let other = values
        .iter()
        .filter(|(key, value)| usual.get(*key) != Some(value));
    other
        .map(|(key, value)| (key.clone(), value.clone()))
        .collect()
}

/// Lays `changes` over the defaults: key by key in a section, and whole anywhere else.
fn laid_over(node: &Node, usual: &Value, changes: &Value) -> Value {
    let (Kind::Section { keys, .. }, Value::Object(usual), Value::Object(changes)) =
        (&node.kind, usual, changes)
    else {
        return changes.clone();
    };
    let mut whole = usual.clone();
    for (key, change) in changes {
        let new = laid_over(keys.get(key).unwrap(), &usual[key], change);
        whole.insert(key.clone(), new);
    }
    Value::Object(whole)
}

/// `5` and `5.0` are one number, as they are for Python.
fn alike(one: &Value, other: &Value) -> bool {
    match (one, other) {
        (Value::Number(one), Value::Number(other)) => one.as_f64() == other.as_f64(),
        (Value::Array(one), Value::Array(other)) => {
            one.len() == other.len() && one.iter().zip(other).all(|(one, other)| alike(one, other))
        }
        (Value::Object(one), Value::Object(other)) => {
            one.len() == other.len()
                && one
                    .iter()
                    .all(|(key, value)| other.get(key).is_some_and(|other| alike(value, other)))
        }
        _ => one == other,
    }
}

#[test]
fn every_file_is_read_as_the_cases_say() {
    let home = tempfile::tempdir().unwrap();
    let folders = folders(home.path());
    let usual = parse("", &folders).unwrap().values;
    let settings = &DEFINITION.settings;
    for case in cases("read") {
        let text = case["file"].as_str().unwrap();
        match parse(text, &folders) {
            Err(refused) => assert_eq!(Some(refused.said.as_str()), case["refused"].as_str()),
            Ok(Settings { values, migration }) => {
                let asked = laid_over(settings, &Value::Object(usual.clone()), &case["is"]);
                let asked = asked.as_object().unwrap();
                let wrong = other_than(asked, &values);
                let wrong: Vec<_> = wrong
                    .iter()
                    .filter(|(key, value)| !alike(value, &asked[*key]))
                    .collect();
                assert!(
                    case["is"].is_object() && wrong.is_empty(),
                    "{text}\n{wrong:?}"
                );
                assert_eq!(
                    migration.found,
                    case["found"].as_i64().unwrap_or(4),
                    "{text}"
                );
                let notes = serde_json::from_value::<Vec<String>>(case["notes"].clone());
                assert_eq!(migration.notes, notes.unwrap_or_default(), "{text}");
            }
        }
    }
}

#[test]
fn a_file_that_only_a_newer_toml_allows_is_refused() {
    let home = tempfile::tempdir().unwrap();
    let folders = folders(home.path());
    let files = cases("newer_toml");
    assert!(files.len() > 9);
    for file in files {
        let text = file.as_str().unwrap();
        let refused = parse(text, &folders).map(|_| text).unwrap_err();
        assert!(refused.keys.is_empty(), "{text}: {}", refused.said);
    }
}

#[test]
fn every_change_leaves_the_rest_of_a_file_alone() {
    let home = tempfile::tempdir().unwrap();
    let folders = folders(home.path());
    let mut wrong = Vec::new();
    for case in cases("write") {
        let text = case["file"].as_str().unwrap();
        let set: Vec<Vec<Value>> = serde_json::from_value(case["set"].clone()).unwrap();
        let paths: Vec<Vec<&str>> = set
            .iter()
            .map(|one| {
                one.iter()
                    .rev()
                    .skip(1)
                    .rev()
                    .map(|key| key.as_str().unwrap())
            })
            .map(Iterator::collect)
            .collect();
        let changes: Vec<_> = paths
            .iter()
            .zip(&set)
            .map(|(path, one)| (path.as_slice(), one.last().unwrap().clone()))
            .collect();
        let (kind, got) = match write::changed(text, &changes, &folders) {
            Ok(written) => ("becomes", written),
            Err(refused) => ("refused", refused.said),
        };
        if Some(got.as_str()) != case[kind].as_str() {
            wrong.push(format!(
                "{set:?} in\n{text}\ngives\n{got}\nnot\n{}",
                case[kind]
            ));
        }
    }
    assert!(wrong.is_empty(), "{}", wrong.join("\n\n"));
}

#[test]
fn a_text_is_written_so_that_it_reads_the_same() {
    let home = tempfile::tempdir().unwrap();
    let folders = folders(home.path());
    for prompt in ["a \"quoted\" \\ line", "two\nlines", "it's", "\u{1}\t", ""] {
        let change = (["coding", "prompt"].as_slice(), prompt.into());
        let written = write::changed("", &[change], &folders).unwrap();
        let read = parse(&written, &folders).unwrap();
        assert_eq!(read.values["coding"]["prompt"], prompt);
    }
}

#[test]
fn a_table_of_the_users_own_names_changes_entry_by_entry() {
    let home = tempfile::tempdir().unwrap();
    let file = "schema_version = 4\n[boundaries.classes]\n# why\nsing = \"deny\" # keep\nweb_search = \"deny\"\n";
    let classes = serde_json::json!({"sing": "deny", "pc_shell": "deny"});
    let change = (["boundaries", "classes"].as_slice(), classes);
    let written = write::changed(file, &[change], &folders(home.path())).unwrap();
    assert_eq!(written, file.replace("web_search", "pc_shell"));
}

#[test]
fn lines_may_end_as_on_windows() {
    let home = tempfile::tempdir().unwrap();
    let file = "[coding]\r\nprompt = \"\"\"a\r\nb\"\"\"\r\n";
    let read = parse(file, &folders(home.path())).unwrap();
    assert_eq!(read.values["coding"]["prompt"], "a\nb");
}

/// Links that no case can hold: Python follows each of them to the end, too.
#[test]
fn a_workspace_is_judged_by_where_its_links_lead() {
    let home = tempfile::tempdir().unwrap();
    let at = |name: &str| home.path().join(name);
    let refused = |name: &str| {
        let text = format!("[files]\nworkspace = \"~/{name}\"\n");
        parse(&text, &folders(home.path()))
            .err()
            .map(|refused| refused.said)
    };
    fs::create_dir(at(".ssh")).unwrap();
    fs::create_dir(at("open")).unwrap();

    let odd = home.path().join(OsStr::from_bytes(b"d\xff"));
    fs::create_dir(&odd).unwrap();
    symlink(at(".ssh"), odd.join("inner")).unwrap();
    symlink(odd.join("inner"), at("by-odd-name")).unwrap();

    symlink(".ssh", at("chain-0")).unwrap();
    for link in 1..60 {
        symlink(format!("chain-{}", link - 1), at(&format!("chain-{link}"))).unwrap();
    }
    symlink("open/../.ssh/keys", at("by-dots")).unwrap();
    for name in ["by-odd-name", "chain-59", "by-dots", "open/../chain-0"] {
        assert!(refused(name).is_some(), "{name}");
    }

    symlink("open", at("fine")).unwrap();
    symlink("round-2", at("round-1")).unwrap();
    symlink("round-1/x", at("round-2")).unwrap();
    for name in ["open", "fine/new", "round-1"] {
        assert_eq!(refused(name), None, "{name}");
    }
}
