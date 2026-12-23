//! Changes to the files of a workspace. The caller holds the workspace, so that no request of the
//! account and no other change runs meanwhile.

use std::{fs::File, io::Write as _};

use rustix::{
    fs::{AtFlags, FileType, Mode, OFlags, Stat, fchmod},
    io::Errno,
};
use serde_json::{Map, Value, json};
use unicode_normalization::UnicodeNormalization as _;

use super::{
    Done, LONGEST_NAME, LONGEST_PATH, OF_THE_SYSTEM, PATH_MARKS, Wrong, is_hidden, kind, map, open,
    parts, preview, revision, seconds,
};
use crate::{
    store::{hex, inside::Inside, random},
    words::strip,
};

/// The folder of the shared artifacts, whose name nothing else takes.
const ARTIFACTS: &str = "artifacts";
/// How many names beside a file are compared before it gets another.
const MOST_BESIDE: usize = 10_000;

/// A name as it is kept, or an error for one that is not what it looks like.
fn name(typed: &str, may_hide: bool) -> Done<String> {
    let name: String = typed.nfc().collect();
    let plain: String = name.nfkc().collect();
    let is_dots = if may_hide {
        matches!(plain.as_str(), "." | "..")
    } else {
        plain.starts_with('.')
    };
    let is_bad = plain.is_empty()
        || is_dots
        || plain.contains(PATH_MARKS)
        || name.contains(is_hidden)
        || strip(&plain) != plain
        || name.len() > LONGEST_NAME;
    if is_bad { Err(Wrong::Value) } else { Ok(name) }
}

/// The parts of a path to write to.
fn to_write(path: &str) -> Done<Vec<String>> {
    let parts: Vec<String> = parts(path)?
        .into_iter()
        .map(|part| name(part, true))
        .collect::<Done<_>>()?;
    let first = parts.first().ok_or(Wrong::Value)?;
    let is_long = parts.join("/").chars().count() > LONGEST_PATH;
    if parts == [ARTIFACTS] || OF_THE_SYSTEM.contains(&first.as_str()) || is_long {
        return Err(Wrong::Value);
    }
    Ok(parts)
}

fn is_revision(words: &str) -> bool {
    words.len() == 64
        && words
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

fn is_file(info: &Stat) -> bool {
    kind(info) == FileType::RegularFile
}

/// The one name of a file, still as `expected`.
fn only_file(folder: &Inside, name: &str, expected: Option<&str>) -> Done<Stat> {
    let info = folder.info(name)?;
    if !is_file(&info) || info.st_nlink != 1 {
        return Err(Wrong::Io);
    }
    if expected.is_some_and(|expected| revision(&info) != expected) {
        return Err(Wrong::Stale);
    }
    Ok(info)
}

/// What a file is once it was written.
fn written(folder: &Inside, parts: &[String]) -> Done<Map<String, Value>> {
    let name = parts.last().ok_or(Wrong::Value)?;
    let info = folder.info(name)?;
    if !is_file(&info) {
        return Err(Wrong::Io);
    }
    Ok(map(json!({
        "path": parts.join("/"),
        "name": name,
        "size": info.st_size,
        "mtime": seconds(&info),
        "revision": revision(&info),
    })))
}

/// A file with the new words, beside the one it is for. It goes when it was not used.
struct Staged<'a> {
    folder: &'a Inside,
    name: String,
}

impl<'a> Staged<'a> {
    fn new(folder: &'a Inside, mode: Mode, data: &[u8]) -> Done<Self> {
        let made = random::<16>().map_err(|_| Wrong::Io)?;
        let name = format!(".jarvis-update-{}.tmp", hex(&made));
        let flags = OFlags::WRONLY | OFlags::CREATE | OFlags::EXCL;
        let mut file: File = folder.file_with(&name, flags, mode)?;
        let staged = Self { folder, name };
        file.write_all(data)?;
        fchmod(&file, mode & (Mode::RWXU | Mode::RWXG | Mode::RWXO))?;
        file.sync_all()?;
        Ok(staged)
    }
}

impl Drop for Staged<'_> {
    fn drop(&mut self) {
        let _ = self.folder.remove(&self.name); // it is gone once it took the file's place
    }
}

/// Puts `data` in place of a file that is still as `expected`, or as it is now. What `saved` tells of
/// the file is read before another change can come.
fn replace(
    folder: &Inside,
    name: &str,
    data: &[u8],
    expected: Option<&str>,
    saved: impl FnOnce() -> Done<Map<String, Value>>,
) -> Done<Map<String, Value>> {
    let before = only_file(folder, name, expected)?;
    let expected = revision(&before);
    let mode = Mode::from_raw_mode(before.st_mode);
    if !mode.contains(Mode::WUSR) {
        return Err(Wrong::Io);
    }
    let staged = Staged::new(folder, mode, data)?;
    let _alone = folder.alone()?;
    only_file(folder, name, Some(&expected))?;
    folder.rename(&staged.name, name)?;
    saved()
}

/// Opens the folder at `parts`, and makes what is missing of it.
fn made(root: &Inside, parts: &[String]) -> Done<Inside> {
    let mut folder = root.step(".")?;
    for part in parts {
        folder = folder.folder(part)?;
    }
    Ok(folder)
}

/// Makes a file, with the folders it is in.
pub fn create(root: &Inside, path: &str, data: &[u8], overwrite: bool) -> Done<Map<String, Value>> {
    let parts = to_write(path)?;
    let (name, above) = parts.split_last().ok_or(Wrong::Value)?;
    let folder = made(root, above)?;
    if overwrite {
        match folder.info(name) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            _ => {
                let before = only_file(&folder, name, None)?;
                let saved = || written(&folder, &parts);
                return replace(&folder, name, data, Some(&revision(&before)), saved);
            }
        }
    }
    let staged = Staged::new(&folder, Mode::RUSR | Mode::WUSR, data)?;
    let _alone = folder.alone()?;
    folder.link(&staged.name, name)?;
    drop(staged);
    written(&folder, &parts)
}

/// Puts `data` in place of a file, one that is still as `expected` when that is said.
pub fn update(
    root: &Inside,
    path: &str,
    data: &[u8],
    expected: Option<&str>,
) -> Done<Map<String, Value>> {
    let parts = to_write(path)?;
    if expected.is_some_and(|expected| !is_revision(expected)) {
        return Err(Wrong::Value);
    }
    let (name, above) = parts.split_last().ok_or(Wrong::Value)?;
    let folder = open(root, above)?;
    replace(&folder, name, data, expected, || written(&folder, &parts))
}

/// Keeps edited text in a file that is still the one that was read.
pub fn save(
    root: &Inside,
    path: &str,
    words: &str,
    expected: &str,
    limit: usize,
) -> Done<Map<String, Value>> {
    let parts = parts(path)?;
    if !is_revision(expected) || words.contains('\0') {
        return Err(Wrong::Value);
    }
    let (name, above) = parts.split_last().ok_or(Wrong::Value)?;
    if words.len() > limit {
        return Err(Wrong::TooLarge);
    }
    let saved = || preview(root, &parts.join("/"), limit);
    replace(
        &open(root, above)?,
        name,
        words.as_bytes(),
        Some(expected),
        saved,
    )
}

/// Where a file written to `path` is kept, which alone says what it is.
pub fn saved(path: &str) -> Done<String> {
    Ok(to_write(path)?.join("/"))
}

/// Where the file at `path` is kept with another name.
pub fn renamed(path: &str, typed: &str) -> Done<String> {
    let mut parts = parts(path)?;
    let new = name(typed, false)?;
    *parts.last_mut().ok_or(Wrong::Value)? = &new;
    let target = parts.join("/");
    if target == ARTIFACTS || target.chars().count() > LONGEST_PATH {
        return Err(Wrong::Value);
    }
    Ok(target)
}

/// Gives a file another name in its folder, and returns its path.
pub fn rename(root: &Inside, path: &str, typed: &str, expected: &str) -> Done<String> {
    let target = renamed(path, typed)?;
    let parts = parts(path)?;
    let (old, above) = parts.split_last().ok_or(Wrong::Value)?;
    if !is_revision(expected) {
        return Err(Wrong::Value);
    }
    let new = target.rsplit('/').next().unwrap_or_default();
    relink(&open(root, above)?, old, new, expected)?;
    Ok(target)
}

/// The driver of the workspace's disk cannot rename without replacing. So the file gets a second
/// name, which fails where there is one, and then loses the first.
fn relink(folder: &Inside, old: &str, new: &str, expected: &str) -> Done<()> {
    let before = only_file(folder, old, Some(expected))?;
    if new == old {
        return Ok(());
    }
    for (at, name) in folder.names()?.enumerate() {
        if at >= MOST_BESIDE {
            return Err(Wrong::Io);
        }
        let name = name?;
        // A name that is no Unicode is no other spelling of the new one.
        if let Ok(name) = std::str::from_utf8(&name)
            && name != old
            && name.nfc().eq(new.chars())
        {
            return Err(Wrong::Exists);
        }
    }
    let _alone = folder.alone()?;
    if revision(&folder.info(old)?) != expected {
        return Err(Wrong::Stale);
    }
    folder.link(old, new)?;
    let is_same = |name| {
        let now = folder.info(name);
        now.is_ok_and(|now| (now.st_dev, now.st_ino) == (before.st_dev, before.st_ino))
    };
    if is_same(old) && is_same(new) && folder.remove(old).is_ok() {
        return Ok(());
    }
    if is_same(old) && is_same(new) {
        let _ = folder.remove(new); // back to one name; what counts is that it was not renamed
    }
    Err(Wrong::Io)
}

/// Deletes a file or folder, never what a link leads to. With `expected` it is one file, still
/// the one that was read.
pub fn delete(
    root: &Inside,
    path: &str,
    recursive: bool,
    expected: Option<&str>,
) -> Done<Map<String, Value>> {
    let parts = to_write(path)?;
    let (name, above) = parts.split_last().ok_or(Wrong::Value)?;
    let folder = open(root, above)?;
    if let Some(expected) = expected {
        if recursive || !is_revision(expected) {
            return Err(Wrong::Value);
        }
        let _alone = folder.alone()?;
        only_file(&folder, name, Some(expected))?;
        folder.remove(name)?;
    } else {
        match kind(&folder.info(name)?) {
            FileType::RegularFile => {
                let _alone = folder.alone()?;
                folder.remove(name)?;
            }
            FileType::Directory if recursive => {
                if is_too_deep(&folder, name.as_bytes(), DEEPEST)? {
                    return Err(Wrong::Unsure);
                }
                remove_all(&folder, name.as_bytes(), DEEPEST, Inside::hold)?;
            }
            FileType::Directory => folder.remove_with(name, AtFlags::REMOVEDIR)?,
            _ => return Err(Wrong::Io),
        }
    }
    Ok(map(json!({"deleted": parts.join("/")})))
}

/// How deep a folder this program deletes may go. Each level takes a descriptor and some of the
/// stack, and a worker can make any number of them.
const DEEPEST: usize = 128;

/// Whether a folder goes deeper than that. It is the Python server's to delete then, whole.
fn is_too_deep(above: &Inside, name: &[u8], left: usize) -> Done<bool> {
    let Some(left) = left.checked_sub(1) else {
        return Ok(true);
    };
    let folder = above.step(name)?;
    let mut below = Vec::new(); // gathered first: reading the names takes a second descriptor
    for name in folder.names()? {
        let name = name?;
        if kind(&folder.info(&name)?) == FileType::Directory {
            below.push(name);
        }
    }
    for name in below {
        if is_too_deep(&folder, &name, left)? {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Deletes a folder with all below it. `hold` may keep other changes out of each folder, the one above
/// first, as everywhere. One that others hold ends it, with the rest still there.
pub fn remove_all(
    above: &Inside,
    name: &[u8],
    left: usize,
    hold: fn(&Inside) -> std::io::Result<()>,
) -> Done<()> {
    let left = left.checked_sub(1).ok_or(Wrong::Io)?;
    let folder = above.step(name)?;
    hold(&folder)?;
    let names: Vec<Vec<u8>> = folder.names()?.collect::<Result<_, Errno>>()?;
    for name in names {
        if kind(&folder.info(&name)?) == FileType::Directory {
            remove_all(&folder, &name, left, hold)?;
        } else {
            folder.remove(&name)?;
        }
    }
    above.remove_with(name, AtFlags::REMOVEDIR)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn what_a_change_tells_of_the_file_is_read_before_another_can_come() {
        let name = format!("jarvis-web-{}", crate::store::token().unwrap());
        let path = std::env::temp_dir().join(name);
        std::fs::create_dir(&path).unwrap();
        std::fs::write(path.join("a"), "old").unwrap();
        let folder = Inside::root(&path).unwrap();
        let is_held = || {
            let other = std::fs::File::open(&path).unwrap();
            assert!(!jarvis_system::alone::hold(
                other,
                std::time::Duration::ZERO
            ));
            Ok(Map::new())
        };
        replace(&folder, "a", b"new", None, is_held).unwrap();
        assert_eq!(std::fs::read(path.join("a")).unwrap(), b"new");
        std::fs::remove_dir_all(path).unwrap();
    }

    #[test]
    fn a_folder_that_goes_very_deep_is_left_whole() {
        let name = format!("jarvis-web-{}", crate::store::token().unwrap());
        let folder = std::env::temp_dir().join(name);
        for (depth, ended) in [(DEEPEST, None), (DEEPEST + 1, Some(Wrong::Unsure))] {
            std::fs::create_dir_all(folder.join("deep").join("d/".repeat(depth - 1))).unwrap();
            let root = Inside::root(&folder).unwrap();
            let done = delete(&root, "deep", true, None);
            assert_eq!(done.err(), ended);
            assert_eq!(folder.join("deep").exists(), depth > DEEPEST);
        }
        std::fs::remove_dir_all(folder).unwrap();
    }
}
