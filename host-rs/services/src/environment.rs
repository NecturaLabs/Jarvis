//! Jarvis's Python environment, which an uninstall removes: whose the files in it are.
//!
//! A file is Jarvis's when a package lists it as its own (`RECORD`), when Python compiled it, or
//! when it is one of the few that `uv` makes. Any other file or link is somebody's own, and then all
//! of the environment stays. No link in it is followed.

use std::{
    collections::HashSet,
    fs, io,
    os::unix::ffi::OsStrExt as _,
    path::{Component, Path, PathBuf},
    sync::LazyLock,
};

use jarvis_settings::words::quoted;
use regex::Regex;

use crate::{
    contract::{CONTRACT, said},
    python::trouble,
};

/// What makes a folder a Python environment.
const MARK: &str = "pyvenv.cfg";

static UV_FILE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(&format!("^(?:{})$", CONTRACT.uv_files)).expect("the contract has a pattern")
});

/// Why nobody can tell whether something is at `path`. `None` when it is there or not.
pub fn unseen(path: &Path) -> Option<io::Error> {
    let why = fs::symlink_metadata(path).err()?;
    let is_gone = matches!(
        why.kind(),
        io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
    );
    (!is_gone).then_some(why)
}

/// The same of what makes `venv` an environment, in words.
pub fn hidden(venv: &Path) -> Option<String> {
    let mark = venv.join(MARK);
    unseen(&mark).map(|why| trouble(&why, &shown(&mark)))
}

/// Why the environment `venv` must not go. `None` when all that is in it is Jarvis's.
pub fn why_it_stays(venv: &Path) -> Option<String> {
    if let Some(why) = hidden(venv).filter(|_| !venv.is_symlink()) {
        return Some(said("venv_unread", &[("why", why)]));
    }
    if venv.is_symlink() || !venv.join(MARK).is_file() {
        return Some(said("venv_changed", &[]));
    }
    let own = Files::of(venv).and_then(|files| files.somebodys(Path::new("")));
    match own {
        Ok(None) => None,
        Ok(Some(own)) => Some(said("venv_own_file", &[("file", quoted(&own))])),
        Err(why) => Some(said("venv_unread", &[("why", why)])),
    }
}

/// Deletes what is Jarvis's in `venv`, and then the folders that are empty.
///
/// So a file that somebody puts there meanwhile stays, with its folder. The mark goes last, and only
/// when nothing else is left: without it a second run would not know what this is.
///
/// # Errors
///
/// Something in it is somebody's own, or cannot be deleted.
pub fn delete(venv: &Path) -> Result<(), String> {
    if let Some(why) = why_it_stays(venv) {
        return Err(why);
    }
    let files = Files::of(venv)?;
    files.delete(Path::new(""))?;
    let (others, folders) = files.listed(Path::new(""))?;
    if !folders.is_empty() || others != [Path::new(MARK)] {
        return Err(said("venv_filled", &[]));
    }
    let mark = venv.join(MARK);
    fs::remove_file(&mark).map_err(|error| trouble(&error, &shown(&mark)))?;
    fs::remove_dir(venv).map_err(|error| trouble(&error, &shown(venv)))
}

struct Files<'a> {
    venv: &'a Path,
    /// What the packages list, as it is named from the environment.
    packaged: HashSet<String>,
}

impl<'a> Files<'a> {
    fn of(venv: &'a Path) -> Result<Self, String> {
        let mut packaged = HashSet::new();
        // A `lib` that cannot be read is found when all is looked at.
        let pythons = names(&venv.join("lib")).unwrap_or_default();
        for python in pythons.iter().filter(|name| name.starts_with("python3")) {
            let packages = format!("lib/{python}/site-packages");
            if !venv.join(&packages).exists() {
                continue;
            }
            let listed = names(&venv.join(&packages))?;
            for package in listed.iter().filter(|name| name.ends_with(".dist-info")) {
                let path = venv.join(&packages).join(package).join("RECORD");
                if path.symlink_metadata().is_err() {
                    continue;
                }
                let listed = fs::read_to_string(&path);
                let listed = listed.map_err(|error| trouble(&error, &shown(&path)))?;
                let names = first_fields(&listed).into_iter();
                packaged.extend(names.map(|name| normal(&Path::new(&packages).join(name))));
            }
        }
        Ok(Self { venv, packaged })
    }

    fn is_ours(&self, name: &Path) -> bool {
        let known = |name: &str| self.packaged.contains(name) || UV_FILE.is_match(name);
        name.as_os_str().as_bytes().ends_with(b".pyc") || name.to_str().is_some_and(known)
    }

    /// The files and links in `folder`, and the folders, each in order.
    fn listed(&self, folder: &Path) -> Result<(Vec<PathBuf>, Vec<PathBuf>), String> {
        // Without a name to join, `join` would only add a slash.
        let place: PathBuf = self.venv.components().chain(folder.components()).collect();
        let trouble = |error| trouble(&error, &shown(&place));
        let (mut files, mut folders) = (Vec::new(), Vec::new());
        for entry in fs::read_dir(&place).map_err(trouble)? {
            let entry = entry.map_err(trouble)?;
            let kind = match entry.file_type().map_err(trouble)?.is_dir() {
                true => &mut folders,
                false => &mut files,
            };
            kind.push(folder.join(entry.file_name()));
        }
        files.sort();
        folders.sort();
        Ok((files, folders))
    }

    /// The first file in `folder` that is somebody's own.
    fn somebodys(&self, folder: &Path) -> Result<Option<String>, String> {
        let (files, folders) = self.listed(folder)?;
        if let Some(own) = files.iter().find(|name| !self.is_ours(name)) {
            return Ok(Some(shown(own)));
        }
        for folder in folders {
            if let Some(own) = self.somebodys(&folder)? {
                return Ok(Some(own));
            }
        }
        Ok(None)
    }

    fn delete(&self, folder: &Path) -> Result<(), String> {
        let (files, folders) = self.listed(folder)?;
        for folder in folders {
            self.delete(&folder)?;
            let place = self.venv.join(folder);
            fs::remove_dir(&place).map_err(|error| trouble(&error, &shown(&place)))?;
        }
        for file in files {
            if file != Path::new(MARK) && self.is_ours(&file) {
                let place = self.venv.join(file);
                fs::remove_file(&place).map_err(|error| trouble(&error, &shown(&place)))?;
            }
        }
        Ok(())
    }
}

fn shown(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// The names in `folder` that are text.
fn names(folder: &Path) -> Result<Vec<String>, String> {
    let trouble = |error| trouble(&error, &shown(folder));
    let mut names = Vec::new();
    for entry in fs::read_dir(folder).map_err(trouble)? {
        let name = entry.map_err(trouble)?.file_name();
        names.extend(name.into_string().ok());
    }
    Ok(names)
}

/// A path without `.` and `..`, by its words alone.
fn normal(path: &Path) -> String {
    let mut whole = PathBuf::new();
    for part in path.components() {
        match part {
            Component::CurDir => {}
            Component::ParentDir if whole.file_name().is_some() => {
                whole.pop();
            }
            part => whole.push(part),
        }
    }
    shown(&whole)
}

/// The first field of each row of a table in CSV, as Python's `csv` reads it.
fn first_fields(text: &str) -> Vec<String> {
    let mut fields = Vec::new();
    let mut letters = text.chars().peekable();
    while letters.peek().is_some() {
        let (mut first, mut column) = (String::new(), 0);
        let (mut quoted, mut begins, mut empty) = (false, true, true);
        while let Some(letter) = letters.next() {
            match letter {
                '"' if quoted && letters.peek() == Some(&'"') => {
                    letters.next();
                    if column == 0 {
                        first.push('"');
                    }
                }
                '"' if quoted => quoted = false,
                '"' if begins => quoted = true,
                ',' if !quoted => column += 1,
                '\n' | '\r' if !quoted => break,
                letter if column == 0 => first.push(letter),
                _ => {}
            }
            begins = letter == ',' && !quoted;
            empty = false;
        }
        if !empty {
            fields.push(first);
        }
    }
    fields
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_table_is_read_as_python_reads_it() {
        // Each from `[row[0] for row in csv.reader(io.StringIO(text, newline="")) if row]`.
        for (text, fields) in [
            ("a.py,x,1\nb/c.py,,\r\n\n", &["a.py", "b/c.py"][..]),
            ("\"a, \"\"b\"\".py\",\"x\ny\",1\nz", &["a, \"b\".py", "z"]),
            ("\"two\nlines\",,\n", &["two\nlines"]),
            ("a\"b\"c,,\n\"a\"b\",,\n", &["a\"b\"c", "ab\""]),
            ("\"open,,\nb,,\n", &["open,,\nb,,\n"]),
            (",x\n", &[""]),
            ("\"\",x\n", &[""]),
        ] {
            assert_eq!(first_fields(text), fields, "{text:?}");
        }
    }

    #[test]
    fn a_name_is_seen_from_the_environment() {
        let from = |name| normal(&Path::new("lib/python3.14/site-packages").join(name));
        assert_eq!(from("../../../bin/x"), "bin/x");
        assert_eq!(from("./a/../b.py"), "lib/python3.14/site-packages/b.py");
        assert_eq!(from("../../../../x"), "../x");
        assert_eq!(from("/etc/x"), "/etc/x");
    }
}
