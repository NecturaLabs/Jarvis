//! What tells one state of a folder of the user's from another, without Git.

use std::{collections::BTreeMap, path::Path};

use aws_lc_rs::digest;
use jarvis_system::inside::Inside;
use rustix::fs::FileType;

use crate::{store::hex, workspace::revision};

const MOST: usize = 20_000;
const DEEPEST: usize = 48;
/// At the top of a workspace, never files of it.
const OF_THE_SYSTEM: [&[u8]; 3] = [b".tmp", b".uploads", b"lost+found"];
/// A commit writes many objects and changes no file of the project.
const OF_GIT: &[u8] = b".git";

type Files = BTreeMap<Vec<u8>, String>;

/// Names every file below `folder` with its revision, and no link is followed. None when not all of it
/// could be looked at: then nothing is proved.
pub fn stamp(folder: &Path) -> Option<String> {
    stamp_of(folder, MOST)
}

fn stamp_of(folder: &Path, most: usize) -> Option<String> {
    let (mut files, mut left) = (Files::new(), most);
    walk(&Inside::root(folder).ok()?, &[], 0, &mut left, &mut files)?;
    let mut all = digest::Context::new(&digest::SHA256);
    for (path, revision) in &files {
        all.update(path);
        all.update(b"\0");
        all.update(revision.as_bytes());
    }
    Some(hex(all.finish().as_ref()))
}

fn walk(
    folder: &Inside,
    above: &[u8],
    depth: usize,
    left: &mut usize,
    files: &mut Files,
) -> Option<()> {
    if depth > DEEPEST {
        return None;
    }
    for name in folder.names().ok()? {
        let name = name.ok()?;
        if depth == 0 && OF_THE_SYSTEM.contains(&&*name) {
            continue;
        }
        let info = folder.info(&name).ok()?;
        let is_folder = FileType::from_raw_mode(info.st_mode) == FileType::Directory;
        if is_folder && name == OF_GIT {
            continue;
        }
        *left = left.checked_sub(1)?;
        let path = [above, &name].concat();
        if is_folder {
            let below = folder.step(&*name).ok()?;
            walk(&below, &[&*path, b"/"].concat(), depth + 1, left, files)?;
        } else {
            files.insert(path, revision(&info));
        }
    }
    Some(())
}

#[cfg(test)]
mod tests {
    use std::fs::{create_dir_all, write};

    use super::*;

    #[test]
    fn a_change_shows_and_what_git_does_not() {
        let root = tempfile::tempdir().unwrap();
        let root = root.path();
        let objects = root.join("app/.git/objects");
        create_dir_all(&objects).unwrap();
        write(root.join("app/main.py"), "ok").unwrap();
        std::os::unix::fs::symlink("/", root.join("all")).unwrap();
        let before = stamp(root).unwrap();
        write(objects.join("ab"), "commit").unwrap();
        assert_eq!(stamp(root).as_ref(), Some(&before));
        write(root.join("app/new.py"), "").unwrap();
        assert_ne!(stamp(root), Some(before));
    }

    #[test]
    fn a_folder_that_is_not_seen_whole_proves_nothing() {
        let root = tempfile::tempdir().unwrap();
        write(root.path().join("a"), "").unwrap();
        write(root.path().join("b"), "").unwrap();
        assert!(stamp_of(root.path(), 2).is_some());
        assert!(stamp_of(root.path(), 1).is_none());
        assert!(stamp(&root.path().join("missing")).is_none());
    }
}
