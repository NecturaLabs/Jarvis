//! What is installed of Strata: its engines, its Control and the picture reader.

use std::{collections::BTreeSet, fs, path::Path};

use jarvis_settings::folders::pure;
use serde_json::{Map, Value};

use crate::{
    Refused,
    contract::{CONTRACT, refused},
    python::holds,
    strata::{Strata, set},
};

/// `shapes/<shape>/engine`, then the folder of a version.
const SHAPE_PARTS: usize = 3;

/// The folder of Strata's components: its engines, its Control and the engines for other models.
pub(crate) fn components(strata: &Strata) -> String {
    pure(&format!("{}/strata/components", strata.components_parent))
}

/// A version, or the folder of one such as `0.1.69-linux-x86_64-hip`, in the order of its numbers.
pub(crate) fn version_key(name: &str) -> Vec<i64> {
    let version = name.split('-').next().unwrap_or_default();
    let number = |part: &str| match part.bytes().all(|byte| byte.is_ascii_digit()) {
        true => part.parse().unwrap_or(-1),
        false => -1,
    };
    version.split('.').map(number).collect()
}

/// The names in a folder. None when it is not there.
pub(crate) fn names(folder: &str) -> impl Iterator<Item = String> {
    let entries = fs::read_dir(folder).into_iter().flatten().flatten();
    entries.filter_map(|entry| entry.file_name().into_string().ok())
}

/// The folder of the Control in use, if it can be told.
pub(crate) fn control_in_use(strata: &Strata) -> Option<String> {
    let path = format!("{}/control/active.json", components(strata));
    let read: Value = serde_json::from_str(&fs::read_to_string(path).ok()?).ok()?;
    let folder = read.get("folder")?.as_str()?;
    (!folder.is_empty() && !folder.contains('/')).then(|| folder.to_owned())
}

/// `FILE:SCALE` as the file and `:SCALE`. Without a scale all of it is the file.
pub fn split_scale(part: &str) -> (&str, &str) {
    match part.rfind(':') {
        Some(colon) if part[colon + 1..].trim().parse::<f64>().is_ok() => part.split_at(colon),
        _ => (part, ""),
    }
}

/// `value` moved to the version in use, each file of a `FILE:SCALE,...` by itself.
///
/// `gone` is the folder of a version that is about to be removed and counts as gone already.
fn current_path(strata: &Strata, value: &str, gone: Option<&str>) -> String {
    let parts: Vec<_> = value.split(',').map(split_scale).collect();
    if let [(_, "")] = parts[..] {
        return moved(strata, value, gone);
    }
    let parts = parts.iter();
    let parts = parts.map(|(file, scale)| moved(strata, file, gone) + scale);
    parts.collect::<Vec<_>>().join(",")
}

/// `value` in the version in use when it names a version of Strata that is gone.
///
/// A run config names files inside the Control and the engine of its day. Once an update has
/// removed those, the same file of the Control in use, or of the newest engine of the same build,
/// stands in. A path whose version is still there, or that the newer one lacks, stays.
fn moved(strata: &Strata, value: &str, gone: Option<&str>) -> String {
    let newer = || {
        let root = components(strata);
        let parts: Vec<_> = value
            .strip_prefix(&format!("{root}/"))?
            .split('/')
            .collect();
        let at = match parts[..] {
            ["control" | "engine", ..] => 1,
            ["shapes", _, "engine", ..] => SHAPE_PARTS,
            _ => return None,
        };
        let version = parts.get(at)?;
        let parent = pure(&format!("{root}/{}", parts[..at].join("/")));
        let named = pure(&format!("{parent}/{version}"));
        if Path::new(&named).exists() && Some(named.as_str()) != gone {
            return None;
        }
        let current = if parts[0] == "control" {
            control_in_use(strata)?
        } else {
            let build = version.split_once('-').map(|(_, build)| build);
            let ending = format!("-{}", build.filter(|build| !build.is_empty())?);
            let same = names(&parent).filter(|name| name.ends_with(&ending));
            let same = same.filter(|name| {
                let folder = format!("{parent}/{name}");
                Path::new(&folder).is_dir() && Some(folder.as_str()) != gone
            });
            same.max_by_key(|name| version_key(name))?
        };
        let newer = pure(&format!("{parent}/{current}/{}", parts[at + 1..].join("/")));
        Path::new(&newer).exists().then_some(newer)
    };
    newer().unwrap_or_else(|| value.to_owned())
}

/// A run config with every path in it moved to the version in use.
pub fn current_paths(strata: &Strata, value: &Value) -> Value {
    match value {
        Value::String(text) => current_path(strata, text, None).into(),
        Value::Array(all) => all.iter().map(|one| current_paths(strata, one)).collect(),
        Value::Object(all) => {
            let entry = |(key, one): (&String, &Value)| (key.clone(), current_paths(strata, one));
            Value::Object(all.iter().map(entry).collect())
        }
        other => other.clone(),
    }
}

/// What the run configs of both modes still name inside `gone`, the folder of a version that is
/// to be removed, and that the version in use does not have. With any, the folder has to stay.
pub fn stranded_files(strata: &Strata, gone: &str) -> Vec<String> {
    let gone = pure(gone);
    let configs = [&strata.run_config, &strata.coding_run_config];
    let configs: BTreeSet<_> = configs.into_iter().filter_map(|path| set(path)).collect();
    let mut stranded = Vec::new();
    for path in configs {
        let read = fs::read_to_string(path).ok();
        let Some(read) = read.and_then(|text| serde_json::from_str(&text).ok()) else {
            continue;
        };
        let mut texts = Vec::new();
        texts_in(&read, &mut texts);
        for text in texts.into_iter().filter(|text| text.contains(&gone)) {
            let moved = current_path(strata, text, Some(&gone));
            if moved == gone || moved.contains(&format!("{gone}/")) {
                stranded.push(text.to_owned());
            }
        }
    }
    stranded
}

fn texts_in<'a>(value: &'a Value, found: &mut Vec<&'a str>) {
    match value {
        Value::String(text) => found.push(text),
        Value::Array(all) => all.iter().for_each(|one| texts_in(one, found)),
        Value::Object(all) => all.values().for_each(|one| texts_in(one, found)),
        _ => {}
    }
}

/// The picture reader of the newest engine that has one.
///
/// An engine made for one kind of model has its own reader, which is used when the run config
/// names one of those. `vision` is what the run config says of its reader.
///
/// # Errors
///
/// No engine has the reader.
pub fn reader(strata: &Strata, vision: &Map<String, Value>) -> Result<String, Refused> {
    let reader = &CONTRACT.profile.reader;
    let root = components(strata);
    let engines = format!("{root}/engine");
    let declared = ["exe", "cpu_exe"]
        .into_iter()
        .find_map(|key| vision.get(key).filter(|value| holds(value)));
    let own = declared
        .and_then(Value::as_str)
        .and_then(|path| own_engines(&root, path));
    let newest = |folder: &str| {
        let with = |name: &String| Path::new(&format!("{folder}/{name}/{reader}")).exists();
        let newest = names(folder).filter(with);
        let newest = newest.max_by_key(|name| version_key(name))?;
        Some(format!("{folder}/{newest}/{reader}"))
    };
    let found = own.and_then(|folder| newest(&folder));
    found.or_else(|| newest(&engines)).ok_or_else(|| {
        let about = [("reader", reader.as_str()), ("engines", &engines)];
        refused("no_reader", &about)
    })
}

/// The folder of the engines for one kind of model, when `declared` is a reader in one of them.
fn own_engines(root: &str, declared: &str) -> Option<String> {
    let declared = pure(declared);
    let parts: Vec<_> = declared
        .strip_prefix(&format!("{root}/"))?
        .split('/')
        .collect();
    let profile = &CONTRACT.profile;
    match parts[..] {
        ["shapes", shape, "engine", .., name]
            if [profile.reader.as_str(), &profile.gpu_reader].contains(&name) =>
        {
            Some(format!("{root}/shapes/{shape}/engine"))
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn versions_are_ordered_by_number() {
        let mut names = ["0.1.10-hip", "new", "0.1.9-hip", "0.1", "0.1.x", "0.2-a.9"];
        names.sort_by_key(|name| version_key(name));
        let ordered = ["new", "0.1", "0.1.x", "0.1.9-hip", "0.1.10-hip", "0.2-a.9"];
        assert_eq!(names, ordered);
    }

    #[test]
    fn only_a_number_behind_a_file_is_its_scale() {
        for (part, file, scale) in [
            ("/a.gguf:0.5", "/a.gguf", ":0.5"),
            ("/a.gguf:-1e-3", "/a.gguf", ":-1e-3"),
            ("/a:b.gguf", "/a:b.gguf", ""),
            ("/a.gguf:", "/a.gguf:", ""),
            ("0.5", "0.5", ""),
        ] {
            assert_eq!(split_scale(part), (file, scale));
        }
    }
}
