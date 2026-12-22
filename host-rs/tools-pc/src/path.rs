//! Paths as Python's `PurePosixPath` and `os.path` read them.

use std::{
    collections::HashMap,
    env,
    ffi::{OsStr, OsString},
    fs,
    os::unix::ffi::OsStrExt as _,
    path::{Path, PathBuf},
};

/// Its parts, without empty ones and `.`. A path from the root begins with `/`, or `//` for exactly
/// two slashes.
pub fn parts(path: &str) -> Vec<&str> {
    let slashes = path.len() - path.trim_start_matches('/').len();
    let root = match slashes {
        0 => None,
        2 => Some("//"),
        _ => Some("/"),
    };
    let names = path.split('/').filter(|part| !matches!(*part, "" | "."));
    root.into_iter().chain(names).collect()
}

/// The last part, or nothing for a path without a name.
pub fn last(path: &str) -> &str {
    path.rsplit('/')
        .find(|part| !matches!(*part, "" | "."))
        .unwrap_or_default()
}

/// `os.path.realpath`: the absolute path that `path` leads to, through every link that can be read.
/// What is missing stays as it is written. A link that leads to itself stands for itself.
pub fn real(path: &Path) -> PathBuf {
    let mut real = PathBuf::from("/");
    if path.is_relative() {
        real = env::current_dir().unwrap_or(real);
    }
    // `None` stands before a link whose target has been followed to its end.
    let mut rest: Vec<(Option<OsString>, PathBuf)> = Vec::new();
    let follow = |rest: &mut Vec<_>, path: &Path| {
        let names = path.as_os_str().as_bytes().rsplit(|byte| *byte == b'/');
        rest.extend(names.map(|name| (Some(OsStr::from_bytes(name).to_owned()), PathBuf::new())));
    };
    follow(&mut rest, path);
    let mut seen: HashMap<PathBuf, Option<PathBuf>> = HashMap::new();
    while let Some((name, link)) = rest.pop() {
        let Some(name) = name else {
            seen.insert(link, Some(real.clone()));
            continue;
        };
        match name.as_bytes() {
            b"" | b"." => continue,
            b".." => {
                real.pop();
                continue;
            }
            _ => real.push(&name),
        }
        if !real.is_symlink() {
            continue;
        }
        if let Some(led) = seen.get(&real) {
            if let Some(led) = led {
                real.clone_from(led);
            }
            continue;
        }
        let Ok(target) = fs::read_link(&real) else {
            continue;
        };
        let link = real.clone();
        if target.is_absolute() {
            real = PathBuf::from("/");
        } else {
            real.pop();
        }
        seen.insert(link.clone(), None);
        rest.push((None, link));
        follow(&mut rest, &target);
    }
    real
}
