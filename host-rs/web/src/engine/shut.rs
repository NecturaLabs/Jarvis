//! What a profile's `files.deny` keeps from the engine and its commands. `webchat/engine_shut.py`
//! in Rust.
//!
//! The engine's file tools get the setting as it is and judge every path by it. What is there when
//! a request begins is also masked in the sandbox, for the commands and for an engine that would
//! not keep to the setting.

use std::{
    collections::VecDeque,
    ffi::OsString,
    fs, io,
    path::{Component, Path, PathBuf},
};

use anyhow::{Context as _, bail};
use jarvis_system::names::{Pattern, folded, one_form, text};
use serde_json::{Value, json};

/// The user's folder as the sandbox names it.
pub const WORKSPACE: &str = "/workspace";
/// The workspace's folder for what a command needs only for a while, and the sandbox's second view
/// of it.
pub const TMP: &str = ".tmp";
pub const SCRATCH: &str = "/tmp";
/// Each is a mount, and a sandbox with thousands starts slowly.
const MOST_MASKS: usize = 500;
/// As many as Linux follows on one path.
const LINKS: usize = 40;

/// The names and the absolute paths the setting holds, each perhaps with wildcards. A path under
/// home is not among them: a workspace is never there.
#[derive(Debug, Default)]
pub struct Shut {
    names: Vec<String>,
    paths: Vec<String>,
}

/// What lays something nobody can read over each file and folder there is now.
#[derive(Debug, PartialEq)]
pub struct Masks {
    /// Options of `bwrap`, after the one that mounts the workspace.
    pub options: Vec<OsString>,
    /// Without it there are more than can be masked, and no command may run.
    pub is_all: bool,
}

impl Shut {
    /// Reads the setting for a workspace, whose own links may lead to what a path names.
    pub fn new(deny: &[String], workspace: &Path) -> anyhow::Result<Self> {
        let entries = deny
            .iter()
            .map(|entry| as_one(entry))
            .collect::<anyhow::Result<Vec<_>>>()?;
        let (mut paths, others): (Vec<_>, Vec<_>) = entries
            .into_iter()
            .partition(|entry| entry.starts_with('/'));
        let mut led = Vec::new();
        for path in &paths {
            led.extend(led_to(path, workspace)?);
        }
        paths.append(&mut led);
        let tmp = format!("{WORKSPACE}/{TMP}/");
        let scratch = |path: &String| Some(format!("{SCRATCH}/{}", path.strip_prefix(&tmp)?));
        let mut scratch: Vec<_> = paths.iter().filter_map(scratch).collect();
        paths.append(&mut scratch);
        let mut told: Vec<String> = Vec::with_capacity(paths.len());
        for path in paths {
            if !told.contains(&path) {
                told.push(path);
            }
        }
        Ok(Self {
            names: others.into_iter().filter(|it| !it.contains('/')).collect(),
            paths: told,
        })
    }

    /// The setting as the engine takes it.
    pub fn told(&self) -> Value {
        json!({"names": self.names, "paths": self.paths})
    }

    /// Finds what is to be masked. An error: the workspace itself cannot be read.
    pub fn masks(&self, workspace: &Path) -> anyhow::Result<Masks> {
        let rules = Rules::new(self);
        let mut found = Found::default();
        let mut folders = if rules.is_empty() {
            Vec::new()
        } else {
            vec![PathBuf::new()]
        };
        while let Some(below) = folders.pop() {
            if found.is_full {
                break;
            }
            let entries = match entries(&workspace.join(&below)) {
                Ok(entries) => entries,
                Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
                Err(error) if below.as_os_str().is_empty() => {
                    return Err(error).context("the workspace cannot be read");
                }
                Err(_) => {
                    found.add(&below, true); // A command could open it and look inside.
                    continue;
                }
            };
            for (name, kind) in entries {
                let path = below.join(&name);
                if path == Path::new(TMP) || !rules.shut(&path) {
                    if kind.is_dir() {
                        folders.push(path);
                    }
                } else if !kind.is_symlink() {
                    // What a link leads to is judged where that is.
                    found.add(&path, kind.is_dir());
                }
            }
        }
        Ok(Masks {
            options: found.options,
            is_all: !found.is_full,
        })
    }
}

fn entries(folder: &Path) -> io::Result<Vec<(OsString, fs::FileType)>> {
    let found = fs::read_dir(folder)?.map(|entry| {
        let entry = entry?;
        Ok((entry.file_name(), entry.file_type()))
    });
    let mut found = still_there(found)?;
    found.sort_by(|(one, _), (other, _)| one.cmp(other));
    Ok(found)
}

/// Leaves out what went away before its kind was known: a disk that does not tell the kinds with the
/// names is asked for each. All else in the folder is still to be judged.
fn still_there<T>(
    found: impl Iterator<Item = io::Result<(OsString, io::Result<T>)>>,
) -> io::Result<Vec<(OsString, T)>> {
    let mut there = Vec::new();
    for entry in found {
        match entry? {
            (name, Ok(kind)) => there.push((name, kind)),
            (_, Err(error)) if error.kind() == io::ErrorKind::NotFound => {}
            (_, Err(error)) => return Err(error),
        }
    }
    Ok(there)
}

/// The rules, each pattern read once for many thousand names.
struct Rules {
    names: Vec<Pattern>,
    /// With how many parts a path has that it can match, the root among them.
    paths: Vec<(usize, Pattern)>,
}

impl Rules {
    fn new(shut: &Shut) -> Self {
        let parts = |path: &str| Path::new(path).components().count();
        Self {
            names: (shut.names.iter())
                .map(|it| Pattern::folded(&one_form(it)))
                .collect(),
            paths: shut
                .paths
                .iter()
                .map(|it| (parts(it), Pattern::new(&one_form(it))))
                .collect(),
        }
    }

    fn is_empty(&self) -> bool {
        self.names.is_empty() && self.paths.is_empty()
    }

    /// Whether a path of the workspace is what the setting names, or in it. The folders above what
    /// it names are not.
    fn shut(&self, path: &Path) -> bool {
        let name = path.file_name().map(text).unwrap_or_default();
        let name = folded(&one_form(&name));
        if self.names.iter().any(|rule| rule.matches(&name)) {
            return true;
        }
        let whole = Path::new(WORKSPACE).join(path);
        let parts: Vec<_> = whole.components().collect();
        self.paths.iter().any(|(depth, rule)| {
            parts.get(..*depth).is_some_and(|parts| {
                let above: PathBuf = parts.iter().collect();
                rule.matches(&one_form(&text(above.as_os_str())))
            })
        })
    }
}

#[derive(Default)]
struct Found {
    options: Vec<OsString>,
    masked: usize,
    is_full: bool, // There were more.
}

impl Found {
    fn add(&mut self, path: &Path, is_folder: bool) {
        if self.masked == MOST_MASKS {
            self.is_full = true;
            return;
        }
        self.masked += 1;
        self.mask(Path::new(WORKSPACE).join(path), is_folder);
        if let Ok(below) = path.strip_prefix(TMP) {
            // Without the slash that joining nothing leaves at the end.
            let seen = Path::new(SCRATCH).join(below).components().collect();
            self.mask(seen, is_folder);
        }
    }

    fn mask(&mut self, path: PathBuf, is_folder: bool) {
        let hide: &[&str] = if is_folder {
            &["--perms", "0000", "--tmpfs"]
        } else {
            &["--ro-bind", "/dev/null"]
        };
        self.options.extend(hide.iter().map(OsString::from));
        self.options.push(path.into_os_string());
    }
}

/// An entry of `files.deny` in one form: a name, a path under home, or an absolute path.
/// `~/notes`, `./notes` and `notes/` are all the path `notes` under home.
fn as_one(entry: &str) -> anyhow::Result<String> {
    let path = entry.trim();
    let path = Path::new(path.strip_prefix("~/").unwrap_or(path));
    let mut one = PathBuf::new();
    for part in path.components() {
        match part {
            Component::CurDir => {}
            Component::ParentDir => bail!("an entry of files.deny can never match: {entry:?}"),
            part => one.push(part),
        }
    }
    let one = text(one.as_os_str());
    if one.is_empty() || one.starts_with('~') {
        bail!("an entry of files.deny can never match: {entry:?}");
    }
    Ok(one)
}

/// A path pattern with the workspace's links followed up to its first wildcard, or None when none
/// leads to another place in the workspace. Where a link cannot be looked at, it is the folder that
/// hides it; an error when that folder is the workspace itself.
fn led_to(pattern: &str, workspace: &Path) -> anyhow::Result<Option<String>> {
    let parts: Vec<OsString> = below_root(Path::new(pattern));
    let is_wild = |part: &OsString| text(part).contains(['*', '?', '[']);
    let fixed = parts.iter().position(is_wild).unwrap_or(parts.len());
    let root = WORKSPACE.trim_start_matches('/');
    let mut ahead: VecDeque<OsString> = parts[..fixed].iter().cloned().collect();
    let mut at: Vec<OsString> = Vec::new();
    let mut links = 0;
    while let Some(part) = ahead.pop_front() {
        if part == ".." {
            at.pop();
            continue;
        }
        at.push(part);
        if at[0] != root || at.len() == 1 {
            continue; // Nothing of this computer is there.
        }
        let here: PathBuf = at[1..].iter().collect();
        let target = match fs::read_link(workspace.join(here)) {
            Ok(target) => target,
            // It is no link, or nothing is there yet.
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::InvalidInput
                        | io::ErrorKind::NotFound
                        | io::ErrorKind::NotADirectory
                ) =>
            {
                continue;
            }
            Err(error) if at.len() == 2 => {
                return Err(error).context("the workspace cannot be read");
            }
            Err(_) => return Ok(Some(as_pattern(&at[..at.len() - 1]))),
        };
        links += 1;
        if links > LINKS {
            return Ok(None);
        }
        if target.is_absolute() {
            at.clear();
        } else {
            at.pop();
        }
        for part in below_root(&target).into_iter().rev() {
            ahead.push_front(part);
        }
    }
    if links == 0 || at.first().is_none_or(|first| first != root) {
        return Ok(None);
    }
    let mut told = as_pattern(&at);
    for part in &parts[fixed..] {
        told.push('/');
        told.push_str(&text(part));
    }
    Ok(Some(told))
}

fn below_root(path: &Path) -> Vec<OsString> {
    path.components()
        .filter(|part| matches!(part, Component::Normal(_) | Component::ParentDir))
        .map(|part| part.as_os_str().to_owned())
        .collect()
}

/// An absolute path of these parts, as a pattern that matches nothing else.
fn as_pattern(parts: &[OsString]) -> String {
    let mut told = String::new();
    for part in parts {
        told.push('/');
        for sign in text(part).chars() {
            if matches!(sign, '*' | '?' | '[') {
                told.extend(['[', sign, ']']);
            } else {
                told.push(sign);
            }
        }
    }
    told
}

#[cfg(test)]
mod tests {
    use std::{collections::BTreeMap, os::unix::fs::PermissionsExt as _};

    use jarvis_system::folder::Private;

    use super::*;

    const CASES: &str = include_str!("../../../../contracts/cases/web_engine.json");

    /// What is masked: true for a folder.
    fn masked(masks: &Masks) -> anyhow::Result<BTreeMap<String, bool>> {
        let mut found = BTreeMap::new();
        let mut options = masks.options.iter().map(|it| text(it));
        while let Some(option) = options.next() {
            let is_folder = option == "--perms";
            let rest: &[&str] = if is_folder {
                &["0000", "--tmpfs"]
            } else {
                assert_eq!(option, "--ro-bind");
                &["/dev/null"]
            };
            for part in rest {
                assert_eq!(options.next().as_deref(), Some(*part));
            }
            found.insert(options.next().context("no path")?, is_folder);
        }
        Ok(found)
    }

    /// `tests/test_webchat_engine_cases.py` holds Python to the same.
    #[test]
    fn what_the_user_shut_is_masked_as_in_python() -> anyhow::Result<()> {
        let cases: Value = serde_json::from_str(CASES)?;
        for case in cases["shut"].as_array().context("no cases")? {
            let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
            for (path, kind) in case["tree"].as_object().context("no tree")? {
                let path = place.path().join(path);
                match kind.as_str() {
                    Some("folder") => fs::create_dir_all(&path)?,
                    Some("file") => {
                        fs::create_dir_all(path.parent().context("no folder")?)?;
                        fs::write(&path, "")?;
                    }
                    Some(target) => {
                        fs::create_dir_all(path.parent().context("no folder")?)?;
                        let target = target.strip_prefix("-> ").context("no kind")?;
                        std::os::unix::fs::symlink(target, &path)?;
                    }
                    None => bail!("no kind"),
                }
            }
            let deny: Vec<String> = serde_json::from_value(case["deny"].clone())?;
            let shut = Shut::new(&deny, place.path())?;
            assert_eq!(shut.told(), case["told"], "{case}");
            let masks = shut.masks(place.path())?;
            assert!(masks.is_all);
            assert_eq!(json!(masked(&masks)?), case["masks"], "{case}");
        }
        for entry in ["", " ", ".", "./", "~", "~/", "~x", "a/../b", "/..", "~/~a"] {
            assert!(
                Shut::new(&[entry.to_owned()], Path::new("/")).is_err(),
                "{entry}"
            );
        }
        Ok(())
    }

    #[test]
    fn what_cannot_be_looked_into_is_masked_whole() -> anyhow::Result<()> {
        let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
        let keys = place.path().join("keys");
        fs::create_dir(&keys)?;
        fs::write(keys.join("door.key"), "")?;
        std::os::unix::fs::symlink("../notes", keys.join("way"))?;
        let deny = |entry: &str| Shut::new(&[entry.to_owned()], place.path());
        let by = |entry: &str| masked(&deny(entry)?.masks(place.path())?);
        let whole = BTreeMap::from([("/workspace/keys".to_owned(), true)]);
        let set = |mode| fs::set_permissions(&keys, fs::Permissions::from_mode(mode));
        set(0o311)?;
        let unlisted = by("*.key");
        // Nobody can tell where a link in it leads.
        set(0o600)?;
        let hidden = by("/workspace/keys/way");
        set(0o700)?;
        assert_eq!(unlisted?, whole);
        assert_eq!(hidden?, whole);

        let tmp = place.path().join(TMP);
        fs::create_dir(&tmp)?;
        fs::set_permissions(&tmp, fs::Permissions::from_mode(0o311))?;
        let both = by("*.key");
        fs::set_permissions(&tmp, fs::Permissions::from_mode(0o700))?;
        let both: Vec<_> = both?.into_keys().collect();
        assert_eq!(
            both,
            [SCRATCH, "/workspace/.tmp", "/workspace/keys/door.key"]
        );

        fs::set_permissions(place.path(), fs::Permissions::from_mode(0o000))?;
        let (listed, led) = (deny("*.key")?.masks(place.path()), deny("/workspace/a"));
        fs::set_permissions(place.path(), fs::Permissions::from_mode(0o700))?;
        assert!(listed.is_err());
        assert!(led.is_err());
        Ok(())
    }

    #[test]
    fn what_goes_away_during_the_look_hides_nothing_beside_it() -> io::Result<()> {
        let looks = |second| {
            let entry = |name: &str, kind| Ok((OsString::from(name), kind));
            let found = [entry("a", Ok(1)), entry("b", second), entry("c", Ok(3))];
            still_there(found.into_iter())
        };
        let gone = looks(Err(io::ErrorKind::NotFound.into()))?;
        assert_eq!(gone, [("a".into(), 1), ("c".into(), 3)]);
        // Of anything else nobody knows what it is: the folder is masked whole.
        assert!(looks(Err(io::ErrorKind::PermissionDenied.into())).is_err());
        Ok(())
    }

    #[test]
    fn more_than_can_be_masked_is_said() -> anyhow::Result<()> {
        let place = Private::new(&std::env::temp_dir(), "jarvis-web-")?;
        for number in 0..MOST_MASKS {
            fs::write(place.path().join(format!("{number}.key")), "")?;
        }
        let shut = Shut::new(&["*.key".to_owned()], place.path())?;
        assert!(shut.masks(place.path())?.is_all);
        fs::write(place.path().join("more.key"), "")?;
        let masks = shut.masks(place.path())?;
        assert!(!masks.is_all);
        assert_eq!(masked(&masks)?.len(), MOST_MASKS);
        Ok(())
    }
}
