//! Puts the files of a case into a folder of its own.

use std::{
    fs::{self, Permissions},
    os::unix::fs::{PermissionsExt as _, symlink},
    path::Path,
    time::Duration,
};

use jarvis_services::Place;
use jarvis_settings::folders::Folders;
use serde_json::Value;

/// Of the computer every case runs on.
const PROCESSORS: usize = 12;

/// Writes one file. A name that ends in a slash is a folder, and what is no text is JSON.
pub fn write(home: &str, name: &str, holds: &Value) {
    let path = Path::new(home).join(name);
    if name.ends_with('/') {
        return fs::create_dir_all(path).unwrap();
    }
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let text = match holds {
        Value::String(text) => text.clone(),
        other => other.to_string(),
    };
    fs::write(&path, text.replace("{home}", home)).unwrap();
    if name.starts_with("state/") {
        // As Jarvis writes them, and reads no others.
        fs::set_permissions(&path, Permissions::from_mode(0o600)).unwrap();
    }
}

pub fn lay_out(home: &str, case: &Value, runs: &Value) {
    if let Some(run) = case["run"].as_str().map(|name| &runs[name]) {
        let mut data = run["data"].as_object().unwrap().clone();
        data.extend(case["change"].as_object().cloned().unwrap_or_default());
        let data = data.into_iter().filter(|(_, value)| value != "gone");
        write(home, "install/run.json", &Value::Object(data.collect()));
        let missing = case["missing"].as_array().cloned().unwrap_or_default();
        for file in run["files"].as_array().unwrap() {
            if !missing.contains(file) {
                write(home, file.as_str().unwrap(), &"".into());
            }
        }
    }
    for (name, holds) in case["files"].as_object().into_iter().flatten() {
        write(home, name, holds);
    }
    for (link, target) in case["links"].as_object().into_iter().flatten() {
        let link = Path::new(home).join(link);
        fs::create_dir_all(link.parent().unwrap()).unwrap();
        let target = target.as_str().unwrap().replace("{home}", home);
        symlink(target, link).unwrap();
    }
}

/// The folders, the Python and the programs of a case, all below `home`.
pub fn place(home: &str, sandbox: bool, case: &Value) -> Place {
    let folder = |name: &str| {
        let own = case["folders"][name].as_str();
        format!("{home}/{}", own.unwrap_or(name)).into()
    };
    let folders = Folders {
        home: home.into(),
        config: folder("config"),
        state: folder("state"),
        data: folder("data"),
    };
    let python = format!("{home}/jarvis/.venv/bin/python");
    let mut place = Place::new(&folders, sandbox, Path::new(&python)).unwrap();
    place.search = format!("{home}/bin").into();
    place.processors = PROCESSORS;
    place.mode_wait = Duration::from_millis(50);
    place.save_wait = Duration::from_millis(50);
    place
}
