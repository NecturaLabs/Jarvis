//! Changes to the files of a workspace. The caller holds the workspace, so that no request of the
//! account and no other change runs meanwhile.

use std::{
    fs::File,
    io::{self, Write as _},
    time::Duration,
};

use jarvis_system::alone::WAIT;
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
    new(&folder, &parts, data, || false)
}

/// Makes a file that is not there yet, with the folders it is in, unless `is_stopped` says so in the
/// moment before it gets its name.
pub fn create_unless(
    root: &Inside,
    path: &str,
    data: &[u8],
    is_stopped: impl Fn() -> bool,
) -> Done<Map<String, Value>> {
    let parts = to_write(path)?;
    let (_, above) = parts.split_last().ok_or(Wrong::Value)?;
    new(&made(root, above)?, &parts, data, is_stopped)
}

fn new(
    folder: &Inside,
    parts: &[String],
    data: &[u8],
    is_stopped: impl Fn() -> bool,
) -> Done<Map<String, Value>> {
    let name = parts.last().ok_or(Wrong::Value)?;
    let staged = Staged::new(folder, Mode::RUSR | Mode::WUSR, data)?;
    let _alone = folder.alone()?;
    if is_stopped() {
        return Err(Wrong::Io);
    }
    folder.link(&staged.name, name)?;
    drop(staged);
    written(folder, parts)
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
                remove_all(&folder, name.as_bytes(), WAIT, Inside::hold)?;
            }
            FileType::Directory => folder.remove_with(name, AtFlags::REMOVEDIR)?,
            _ => return Err(Wrong::Io),
        }
    }
    Ok(map(json!({"deleted": parts.join("/")})))
}

/// How many folders in each other are open at once while they are deleted. Each takes a descriptor and
/// some of the stack, and a worker can make any number of them.
const OPEN_AT_ONCE: usize = 128;
/// How often a folder is gone through for what was moved right into it. Somebody may make new folders in
/// it all the while, and this has to end.
const MOST_ROUNDS: usize = 1000;

/// None for what another deleted or moved away meanwhile.
fn there<T>(found: io::Result<T>) -> Done<Option<T>> {
    match found {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(None),
        found => Ok(Some(found?)),
    }
}

/// Deletes a folder with all below it, but what is gone by then. `hold` may keep other changes out of
/// each folder, the one above first, as everywhere. One that others hold ends it, with the rest still
/// there. All of them together are waited for no longer than `wait`. It returns what is left of that.
pub fn remove_all(
    above: &Inside,
    name: &[u8],
    wait: Duration,
    hold: fn(&Inside, Duration) -> io::Result<Duration>,
) -> Done<Duration> {
    let mut removal = Removal {
        hold,
        wait,
        name: format!(".{}", hex(&random::<16>().map_err(|_| Wrong::Io)?)),
        raised: 0,
    };
    removal.folder(above, name, None, OPEN_AT_ONCE)?;
    Ok(removal.wait)
}

struct Removal {
    hold: fn(&Inside, Duration) -> io::Result<Duration>,
    wait: Duration,
    /// How the names begin of folders that were too deep where they were.
    name: String,
    /// How many of those there were.
    raised: usize,
}

impl Removal {
    /// Deletes the folder `name`. `top` is the one that is deleted with all of them. What is deeper than
    /// may be open is moved right into it first, and is deleted from there.
    fn folder(
        &mut self,
        above: &Inside,
        name: &[u8],
        top: Option<&Inside>,
        left: usize,
    ) -> Done<()> {
        if let (0, Some(top)) = (left, top) {
            let new = format!("{}-{}", self.name, self.raised);
            self.raised += 1;
            return there(above.give_as(name, top, &new)).map(drop);
        }
        let Some(folder) = there(above.step(name))? else {
            return Ok(());
        };
        self.wait = (self.hold)(&folder, self.wait)?;
        let Some(now) = there(above.info(name))? else {
            return Ok(());
        };
        let held = folder.info(".")?;
        if (now.st_dev, now.st_ino) != (held.st_dev, held.st_ino) {
            return Err(Wrong::Io);
        }
        for _ in 0..MOST_ROUNDS {
            let raised = self.raised;
            let names: Vec<Vec<u8>> = folder.names()?.collect::<Result<_, Errno>>()?;
            for name in names {
                match there(folder.info(&name))?.as_ref().map(kind) {
                    Some(FileType::Directory) => {
                        self.folder(&folder, &name, Some(top.unwrap_or(&folder)), left - 1)?;
                    }
                    Some(_) => drop(there(folder.remove(&name))?),
                    None => {}
                }
            }
            if top.is_some() || self.raised == raised {
                break; // else some were moved into this one
            }
        }
        there(above.remove_with(name, AtFlags::REMOVEDIR))?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use std::{cell::RefCell, path::PathBuf};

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

    fn place() -> (std::path::PathBuf, Inside) {
        let name = format!("jarvis-web-{}", crate::store::token().unwrap());
        let path = std::env::temp_dir().join(name);
        std::fs::create_dir(&path).unwrap();
        let root = Inside::root(&path).unwrap();
        (path, root)
    }

    /// Holds a folder while `change` begins, and lets go of it after `meanwhile`.
    fn held<T: Send>(
        folder: &std::path::Path,
        change: impl FnOnce() -> T + Send,
        meanwhile: impl FnOnce(),
    ) -> T {
        let held = std::fs::File::open(folder).unwrap();
        held.lock().unwrap();
        std::thread::scope(|scope| {
            let late = scope.spawn(change);
            std::thread::sleep(std::time::Duration::from_millis(300));
            assert!(!late.is_finished());
            meanwhile();
            drop(held);
            late.join().unwrap()
        })
    }

    #[test]
    fn a_new_file_and_a_deleted_one_wait_for_the_change_before() {
        let (path, root) = place();
        let new = || create(&root, "a", b"new", false);
        held(&path, new, || assert!(!path.join("a").exists())).unwrap();
        let gone = || delete(&root, "a", false, None);
        held(&path, gone, || assert!(path.join("a").exists())).unwrap();
        assert!(!path.join("a").exists());
        std::fs::remove_dir_all(path).unwrap();
    }

    #[test]
    fn an_overwrite_keeps_what_was_saved_meanwhile() {
        for (before, wrong) in [(Some("old"), Wrong::Stale), (None, Wrong::Exists)] {
            let (path, root) = place();
            if let Some(words) = before {
                std::fs::write(path.join("a"), words).unwrap();
            }
            let new = || create(&root, "a", b"mine", true);
            let done = held(&path, new, || {
                std::fs::write(path.join("a"), "saved").unwrap()
            });
            assert_eq!(done.err(), Some(wrong));
            assert_eq!(std::fs::read(path.join("a")).unwrap(), b"saved");
            assert_eq!(std::fs::read_dir(&path).unwrap().count(), 1);
            std::fs::remove_dir_all(path).unwrap();
        }
    }

    #[test]
    fn a_file_that_is_stopped_while_it_is_written_does_not_get_its_name() {
        let (path, root) = place();
        let stopped = std::sync::atomic::AtomicBool::new(false);
        let order = std::sync::atomic::Ordering::SeqCst;
        let new = || create_unless(&root, "a", b"new", || stopped.load(order));
        let done = held(&path, new, || stopped.store(true, order));
        assert_eq!(done.err(), Some(Wrong::Io));
        assert_eq!(std::fs::read_dir(&path).unwrap().count(), 0);
        std::fs::remove_dir_all(path).unwrap();
    }

    #[test]
    fn a_folder_moved_away_from_one_that_is_deleted_keeps_its_files() {
        let (path, root) = place();
        let inside = path.join("notes/deeper");
        std::fs::create_dir_all(&inside).unwrap();
        std::fs::write(inside.join("a"), "old").unwrap();
        let away = || std::fs::rename(&inside, path.join("kept")).unwrap();
        held(&inside, || delete(&root, "notes", true, None), away).unwrap();
        assert!(!path.join("notes").exists());
        assert_eq!(std::fs::read(path.join("kept/a")).unwrap(), b"old");
        std::fs::remove_dir_all(path).unwrap();
    }

    #[test]
    fn a_folder_is_deleted_whole_when_files_in_it_go_meanwhile() {
        let (path, root) = place();
        let (folder, deeper) = (path.join("notes"), path.join("notes/deeper"));
        std::fs::create_dir(&folder).unwrap();
        for at in 0..100 {
            if at == 50 {
                std::fs::create_dir(&deeper).unwrap(); // a disk may list them in either order
            }
            std::fs::write(folder.join(at.to_string()), "").unwrap();
        }
        let rest = || {
            for at in 0..100 {
                let _ = std::fs::remove_file(folder.join(at.to_string()));
            }
        };
        held(&deeper, || delete(&root, "notes", true, None), rest).unwrap();
        assert!(!folder.exists());
        std::fs::remove_dir_all(path).unwrap();
    }

    #[test]
    fn a_delete_waits_no_longer_for_many_folders_than_for_one() {
        let (path, root) = place();
        std::fs::create_dir_all(path.join("a/b/c")).unwrap();
        // Each folder takes a part of the one wait, and the third finds none left.
        let hold: fn(&Inside, Duration) -> io::Result<Duration> = |_, wait| {
            let left = wait.checked_sub(Duration::from_secs(2));
            left.ok_or_else(|| io::ErrorKind::TimedOut.into())
        };
        let done = remove_all(&root, b"a", Duration::from_secs(5), hold);
        assert_eq!(done.err(), Some(Wrong::Busy));
        assert!(path.join("a/b/c").exists());
        std::fs::remove_dir_all(path).unwrap();
    }

    #[test]
    fn a_folder_of_any_depth_is_deleted_with_few_of_them_open() {
        let (path, root) = place();
        for depth in [
            OPEN_AT_ONCE - 1,
            OPEN_AT_ONCE,
            OPEN_AT_ONCE + 1,
            3 * OPEN_AT_ONCE,
        ] {
            let mut deep = Inside::root(&path).unwrap();
            for _ in 0..depth {
                deep = deep.folder("deep").unwrap();
                for beside in ["a", "z"] {
                    deep.folder(beside).unwrap().folder("empty").unwrap();
                }
            }
            std::fs::write(path.join("deep/file"), "").unwrap();
            delete(&root, "deep", true, None).unwrap();
            assert_eq!(std::fs::read_dir(&path).unwrap().count(), 0, "{depth}");
        }
        std::fs::remove_dir_all(path).unwrap();
    }

    #[test]
    fn deleting_a_folder_ends_though_somebody_makes_new_ones_in_it() {
        thread_local! {
            static TOP: RefCell<(PathBuf, usize)> = RefCell::default();
        }
        let (path, root) = place();
        std::fs::create_dir_all(path.join("a/b")).unwrap();
        TOP.set((path.join("a"), 0));
        let hold = |_: &Inside, wait| {
            TOP.with_borrow_mut(|(top, made)| {
                let new = top.join("new");
                if !new.exists() && *made < 3 * MOST_ROUNDS {
                    *made += 1;
                    std::fs::create_dir_all(new.join("d/".repeat(OPEN_AT_ONCE + 1))).unwrap();
                }
            });
            Ok(wait)
        };
        let done = remove_all(&root, b"a", WAIT, hold);
        assert_eq!(done.err(), Some(Wrong::Io));
        assert!(TOP.with_borrow(|(_, made)| *made <= MOST_ROUNDS + 1));
        std::fs::remove_dir_all(path).unwrap();
    }
}
