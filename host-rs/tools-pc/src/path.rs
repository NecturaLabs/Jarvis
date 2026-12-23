//! Paths as Python's `PurePosixPath` and `os.path` read them.

use std::{
    collections::HashMap,
    env,
    ffi::{OsStr, OsString},
    fs,
    os::unix::ffi::OsStrExt as _,
    path::{Component, Path, PathBuf},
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

/// Names on the way through links after which a path is not followed further. No real one comes near.
const STEPS: usize = 200_000;

/// `os.path.realpath`: the absolute path that `path` leads to, through every link that can be read.
/// What is missing stays as it is written. A link that leads to itself stands for itself, and
/// so does one that leads on without an end: whoever opens the path then meets a link and refuses it.
pub fn real(path: &Path) -> PathBuf {
    follow(path, &mut HashMap::new(), &mut Vec::new()).0
}

/// An absolute path without its `.` and `..`, by its names alone.
pub fn plain(path: &Path) -> PathBuf {
    let mut plain = PathBuf::from("/");
    for part in path.components() {
        match part {
            Component::Normal(name) => plain.push(name),
            Component::ParentDir => {
                plain.pop();
            }
            _ => {}
        }
    }
    plain
}

/// Where links lead, kept from one path to the next: each of many that lead to one another is then
/// followed once.
#[derive(Default)]
pub struct Links(HashMap<PathBuf, Option<PathBuf>>);

impl Links {
    /// Nothing when the path leads on without an end.
    pub fn real(&mut self, path: &Path) -> Option<PathBuf> {
        let mut added = Vec::new();
        let (real, way) = follow(path, &mut self.0, &mut added);
        if way != Way::Whole {
            // Where the links of a loop lead depends on which one comes first.
            for link in &added {
                self.0.remove(link);
            }
        }
        (way != Way::Endless).then_some(real)
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Way {
    Whole,
    /// A link led to itself.
    Looped,
    Endless,
}

/// Follows a path, with the links that are `seen` already and those that are `added` to them.
fn follow(
    path: &Path,
    seen: &mut HashMap<PathBuf, Option<PathBuf>>,
    added: &mut Vec<PathBuf>,
) -> (PathBuf, Way) {
    let (mut way, mut steps) = (Way::Whole, 0);
    let mut real = PathBuf::from("/");
    if path.is_relative() {
        real = env::current_dir().unwrap_or(real);
    }
    // `None` stands before a link whose target has been followed to its end.
    let mut rest: Vec<(Option<OsString>, PathBuf)> = Vec::new();
    let walk = |rest: &mut Vec<_>, path: &Path| {
        let names = path.as_os_str().as_bytes().rsplit(|byte| *byte == b'/');
        rest.extend(names.map(|name| (Some(OsStr::from_bytes(name).to_owned()), PathBuf::new())));
    };
    walk(&mut rest, path);
    while let Some((name, link)) = rest.pop() {
        steps += 1;
        if steps == STEPS {
            way = Way::Endless;
            if let Some(first) = rest.iter().position(|(name, _)| name.is_none()) {
                real.clone_from(&rest[first].1);
                rest.truncate(first);
                continue;
            }
        }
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
        if way == Way::Endless || !real.is_symlink() {
            continue;
        }
        if let Some(led) = seen.get(&real) {
            match led {
                Some(led) => real.clone_from(led),
                None => way = Way::Looped,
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
        added.push(link.clone());
        rest.push((None, link));
        walk(&mut rest, &target);
    }
    (real, way)
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::os::unix::fs::symlink;

    use super::*;
    use crate::home::Home;

    #[test]
    fn a_link_that_leads_on_without_an_end_stands_for_itself() {
        let home = Home::new();
        home.put("far/a/x.md", "");
        for link in 0..600 {
            let target = format!("{}n{}", "a/../".repeat(400), link + 1);
            symlink(target, home.at(&format!("far/n{link}"))).unwrap();
        }
        symlink("far/n0", home.at("long")).unwrap();
        symlink("far/n599", home.at("short")).unwrap();
        for (path, leads) in [
            ("long", "long"),
            ("long/b.md", "long/b.md"),
            ("short", "far/n600"),
        ] {
            assert_eq!(real(&home.at(path)), home.at(leads), "{path}");
        }
        let mut links = Links::default();
        assert_eq!(links.real(&home.at("long")), None);
        assert_eq!(links.real(&home.at("short")), Some(home.at("far/n600")));
    }

    /// In whatever order they are asked for, loops among them.
    #[test]
    fn links_that_are_shared_lead_where_each_leads_alone() {
        let home = Home::new();
        home.put("end/a.md", "");
        for (link, target) in [
            ("one", "two"),
            ("two", "three/."),
            ("three", "end"),
            ("in", "one/a.md"),
            ("round", "about"),
            ("about", "round/x"),
            ("into", "round"),
            ("gone", "nowhere/b"),
        ] {
            symlink(target, home.at(link)).unwrap();
        }
        let mut names = [
            "one", "two", "three", "in", "round", "about", "into", "gone", "one/a.md", "into/y",
        ];
        for _ in 0..names.len() {
            names.rotate_left(1);
            let mut links = Links::default();
            for name in names.iter().chain(names.iter().rev()) {
                let path = home.at("").join(name);
                assert_eq!(links.real(&path), Some(real(&path)), "{name} in {names:?}");
            }
        }
    }
}
