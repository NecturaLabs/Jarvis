//! How full the user's disks are.

use std::{
    ffi::OsString,
    fs,
    os::unix::ffi::{OsStrExt as _, OsStringExt as _},
    os::unix::fs::MetadataExt as _,
    path::{Path, PathBuf},
    sync::Arc,
};

use jarvis_tools_web::text::is_space;

use crate::Pc;

/// Bytes of a file system.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Space {
    pub total: u64,
    pub used: u64,
}

/// One file system, by the name it is shown by.
#[derive(Clone, Debug)]
pub struct Disk {
    pub name: String,
    pub space: Space,
    /// Where it is mounted, as far as that is known.
    pub point: Option<PathBuf>,
    /// What tells it from another. Two with one of these in common are the same.
    is: Vec<Mark>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum Mark {
    /// The type and the source of its mount. Two subvolumes of btrfs have one source, and a device number each.
    Source(Vec<u8>, Vec<u8>),
    Device(u64),
    Space(Space),
}

impl Disk {
    /// The file system that a folder is on. It waits for that one, which may be on another computer.
    pub fn read(name: String, folder: &Path, mounts: &Path, pc: &Arc<dyn Pc>) -> Option<Self> {
        let space = pc.space(folder)?;
        let mounts = fs::read(mounts).unwrap_or_default();
        let (point, is) = match mount(folder, &mounts) {
            Some(mount) => {
                let point = OsString::from_vec(mount.point);
                (
                    Some(point.into()),
                    vec![Mark::Source(mount.kind, mount.source)],
                )
            }
            None => {
                let device = Mark::Device(fs::metadata(folder).ok()?.dev());
                (None, vec![device, Mark::Space(space)])
            }
        };
        Some(Self {
            name,
            space,
            point,
            is,
        })
    }

    pub fn is_same(&self, other: &Self) -> bool {
        self.is.iter().any(|mark| other.is.contains(mark))
    }
}

struct Mount {
    point: Vec<u8>,
    kind: Vec<u8>,
    source: Vec<u8>,
}

/// The mount that a folder is on, from the text of `mountinfo`.
fn mount(folder: &Path, mounts: &[u8]) -> Option<Mount> {
    const POINT: usize = 4;
    let folder = fs::canonicalize(folder).unwrap_or_else(|_| PathBuf::from(folder));
    let folder = folder.as_os_str().as_bytes();
    let mut best: Option<Mount> = None;
    for line in mounts.split(|byte| *byte == b'\n') {
        let Some(at) = line.windows(3).position(|part| part == b" - ") else {
            continue;
        };
        let (mut head, mut tail) = (words(&line[..at]), words(&line[at + 3..]));
        let (Some(point), Some(kind), Some(source)) = (head.nth(POINT), tail.next(), tail.next())
        else {
            continue;
        };
        let point = plain(point);
        let below = point.strip_suffix(b"/").unwrap_or(&point);
        let is_on = folder == point
            || folder
                .strip_prefix(below)
                .is_some_and(|rest| rest.starts_with(b"/"));
        // Of two at one place the later one lies over the other.
        if is_on && best.as_ref().is_none_or(|on| point.len() >= on.point.len()) {
            best = Some(Mount {
                point,
                kind: plain(kind),
                source: plain(source),
            });
        }
    }
    best
}

fn words(line: &[u8]) -> impl Iterator<Item = &[u8]> {
    let is_space = |byte: &u8| byte.is_ascii() && is_space(char::from(*byte));
    line.split(is_space).filter(|word| !word.is_empty())
}

/// A field with its escapes decoded: `\040` is a space.
fn plain(field: &[u8]) -> Vec<u8> {
    let mut plain = Vec::with_capacity(field.len());
    let mut rest = field;
    while let Some((first, after)) = rest.split_first() {
        let octal = after
            .get(..3)
            .filter(|digits| digits.iter().all(|digit| (b'0'..=b'7').contains(digit)))
            .and_then(|digits| u8::from_str_radix(std::str::from_utf8(digits).ok()?, 8).ok());
        match octal.filter(|_| *first == b'\\') {
            Some(byte) => {
                plain.push(byte);
                rest = &after[3..];
            }
            None => {
                plain.push(*first);
                rest = after;
            }
        }
    }
    plain
}

#[cfg(test)]
#[expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]
mod tests {
    use super::*;

    const MOUNTS: &str = "26 1 0:33 /@ / rw shared:1 - btrfs /dev/mapper/root rw\n\
        27 26 0:35 /@home /home rw shared:2 - btrfs /dev/mapper/root rw\n\
        40 26 8:33 / /mnt/my\\040disk rw - ext4 /dev/sdc1 rw\n";

    fn on(folder: &str, mounts: &str) -> (String, String) {
        let mount = mount(Path::new(folder), mounts.as_bytes()).unwrap();
        (
            String::from_utf8(mount.kind).unwrap(),
            String::from_utf8(mount.source).unwrap(),
        )
    }

    /// As `test_the_mount_a_path_is_on_is_found` in `tests/test_pc_stats.py`.
    #[test]
    fn the_mount_that_a_folder_is_on_is_found() {
        for (folder, kind, from) in [
            ("/", "btrfs", "/dev/mapper/root"),
            ("/home/me", "btrfs", "/dev/mapper/root"),
            ("/homework", "btrfs", "/dev/mapper/root"),
            ("/mnt/my disk/x", "ext4", "/dev/sdc1"),
            ("/mnt/my diskette", "btrfs", "/dev/mapper/root"),
        ] {
            assert_eq!(on(folder, MOUNTS), (kind.into(), from.into()), "{folder}");
        }
        let over = format!("{MOUNTS}50 27 0:50 / /home rw - tmpfs tmpfs rw\nno mount\n");
        assert_eq!(on("/home/me", &over), ("tmpfs".into(), "tmpfs".into()));
        assert!(mount(Path::new("/home"), b"").is_none());
    }
}
