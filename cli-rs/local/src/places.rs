//! Where a file can be on this PC when nobody says where: the home folder and the drives.
use std::path::{Path, PathBuf};

/// The folders a search for a name begins with, and those it never enters by itself.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Places {
    pub home: Option<PathBuf>,
    /// The drives built into this PC, except what only the system uses.
    pub drives: Vec<PathBuf>,
    /// Network and removable drives, and what only looks like a folder. They can take forever.
    pub closed: Vec<PathBuf>,
}

impl Places {
    pub fn of_this_pc() -> Self {
        let (drives, closed) = drives();
        Self {
            home: std::env::home_dir().filter(|home| home.is_absolute()),
            drives,
            closed,
        }
    }

    /// Whether a folder holds so much that is not the user's own that a search has to choose.
    pub(crate) fn wide(&self, folder: &Path) -> bool {
        folder.parent().is_none()
            || self.drives.iter().any(|drive| drive == folder)
            || self
                .home
                .as_ref()
                .is_some_and(|home| home.starts_with(folder))
    }

    pub(crate) fn closed(&self, folder: &Path) -> bool {
        self.closed.iter().any(|closed| closed == folder)
    }

    /// Where to look for a name after the open folder: the home folder, then each drive.
    pub(crate) fn all(&self) -> impl Iterator<Item = &PathBuf> {
        self.home.iter().chain(&self.drives)
    }
}

/// A folder that seldom holds what the user is looking for: hidden ones, caches and the system's own.
/// `top` says that it lies right in a drive.
pub(crate) fn unlikely(name: &str, top: bool) -> bool {
    let name = name.to_lowercase();
    name.starts_with(['.', '$'])
        || matches!(
            name.as_str(),
            "appdata"
                | "library"
                | "cache"
                | "caches"
                | "target"
                | "windows"
                | "program files"
                | "program files (x86)"
                | "programdata"
                | "system volume information"
                | "lost+found"
        )
        || top
            && matches!(
                name.as_str(),
                "bin"
                    | "boot"
                    | "efi"
                    | "etc"
                    | "lib"
                    | "lib32"
                    | "lib64"
                    | "private"
                    | "recovery"
                    | "sbin"
                    | "snap"
                    | "system"
                    | "tmp"
                    | "usr"
                    | "var"
            )
}

/// The drives, and the mounted folders that a search keeps out of.
#[cfg(target_os = "linux")]
fn drives() -> (Vec<PathBuf>, Vec<PathBuf>) {
    let mounts = std::fs::read_to_string("/proc/self/mountinfo").unwrap_or_default();
    let removable = |device: &str| {
        let name = Path::new(device).file_name().unwrap_or_default();
        let Ok(device) = std::fs::canonicalize(Path::new("/sys/class/block").join(name)) else {
            return false;
        };
        // A partition lies in the folder of its disk.
        [Some(device.as_path()), device.parent()]
            .into_iter()
            .flatten()
            .filter_map(|disk| std::fs::read_to_string(disk.join("removable")).ok())
            .any(|said| said.trim() == "1")
    };
    let (mut drives, closed) = mounted(&mounts, removable);
    // A single file can be mounted, too.
    drives.retain(|drive| drive.is_dir());
    (drives, closed)
}

#[cfg(any(target_os = "linux", test))]
fn mounted(table: &str, removable: impl Fn(&str) -> bool) -> (Vec<PathBuf>, Vec<PathBuf>) {
    const SYSTEM: [&str; 11] = [
        "/boot", "/dev", "/efi", "/etc", "/home", "/proc", "/run", "/snap", "/sys", "/usr", "/var",
    ];
    let (mut drives, mut closed) = (Vec::new(), Vec::new());
    for line in table.lines() {
        let Some((before, after)) = line.split_once(" - ") else {
            continue;
        };
        let mut kinds = after.split(' ');
        let (Some(at), Some(kind), Some(device)) =
            (before.split(' ').nth(4), kinds.next(), kinds.next())
        else {
            continue;
        };
        let at = PathBuf::from(plain(at));
        // Under WSL a drive of Windows is a network folder with the letter as its device.
        let letter = kind == "9p" && device.as_bytes().get(1) == Some(&b':');
        let disk = device.starts_with("/dev/")
            && !device.starts_with("/dev/loop")
            && !device.starts_with("/dev/fuse")
            || matches!(kind, "zfs" | "bcachefs")
            || letter;
        if !disk && kind != "tmpfs" || disk && !letter && removable(&plain(device)) {
            closed.push(at);
        } else if disk && !SYSTEM.iter().any(|system| at.starts_with(system)) {
            drives.push(at);
        }
    }
    for paths in [&mut drives, &mut closed] {
        paths.sort();
        paths.dedup();
    }
    // What holds the system comes last: the user's own things are seldom there.
    drives.sort_by_key(|drive| drive.parent().is_none());
    (drives, closed)
}

/// Spaces and the like are written as `\040` in the table.
#[cfg(any(target_os = "linux", test))]
fn plain(raw: &str) -> String {
    let mut out = Vec::new();
    let bytes = raw.as_bytes();
    let mut at = 0;
    while at < bytes.len() {
        let code = (bytes[at] == b'\\')
            .then(|| raw.get(at + 1..at + 4))
            .flatten()
            .and_then(|digits| u8::from_str_radix(digits, 8).ok());
        out.push(code.unwrap_or(bytes[at]));
        at += if code.is_some() { 4 } else { 1 };
    }
    String::from_utf8_lossy(&out).into_owned()
}

#[cfg(windows)]
fn drives() -> (Vec<PathBuf>, Vec<PathBuf>) {
    use windows_sys::Win32::Storage::FileSystem::{GetDriveTypeW, GetLogicalDrives};
    /// `DRIVE_FIXED`
    const BUILT_IN: u32 = 3;
    // SAFETY: it takes nothing and returns one bit for each letter.
    let letters = unsafe { GetLogicalDrives() };
    let (mut drives, mut closed) = (Vec::new(), Vec::new());
    for (bit, letter) in ('A'..='Z').enumerate() {
        if letters & (1 << bit) == 0 {
            continue;
        }
        let path = format!("{letter}:\\");
        let wide: Vec<u16> = path.encode_utf16().chain([0]).collect();
        // SAFETY: `wide` ends with a zero and lives through the call.
        let kind = unsafe { GetDriveTypeW(wide.as_ptr()) };
        let list = if kind == BUILT_IN {
            &mut drives
        } else {
            &mut closed
        };
        list.push(PathBuf::from(path));
    }
    (drives, closed)
}

#[cfg(not(any(target_os = "linux", windows)))]
fn drives() -> (Vec<PathBuf>, Vec<PathBuf>) {
    // What is plugged in and the network are all in there.
    let closed = ["/Volumes", "/dev", "/net", "/System/Volumes"];
    (vec!["/".into()], closed.map(PathBuf::from).to_vec())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_drive_is_a_disk_built_into_this_pc() {
        let table = "\
22 1 0:20 / / rw shared:1 - btrfs /dev/mapper/root rw
23 22 0:21 / /proc rw - proc proc rw
24 22 0:22 / /tmp rw - tmpfs tmpfs rw
25 22 0:20 /@home /home rw - btrfs /dev/mapper/root rw
26 22 8:2 / /data/My\\040Games rw - ext4 /dev/sdb2 rw
27 22 8:1 / /boot rw - vfat /dev/sda1 rw
28 22 8:9 / /media/stick rw - exfat /dev/sdc1 rw
29 22 0:50 / /mnt/nas rw - nfs4 example:/files rw
30 22 7:1 / /mnt/image rw - squashfs /dev/loop1 ro
31 22 0:51 / /mnt/c rw - 9p C:\\134 rw
32 22 0:52 / /home/someone/remote rw - fuse.sshfs someone@example: rw
broken line";
        let (drives, closed) = mounted(table, |device| device == "/dev/sdc1");
        let paths = |list: &[&str]| list.iter().map(PathBuf::from).collect::<Vec<_>>();
        assert_eq!(drives, paths(&["/data/My Games", "/mnt/c", "/"]));
        assert_eq!(
            closed,
            paths(&[
                "/home/someone/remote",
                "/media/stick",
                "/mnt/image",
                "/mnt/nas",
                "/proc"
            ])
        );
    }

    #[test]
    fn a_folder_above_the_home_folder_is_wide() {
        let here = |path: &str| std::path::absolute(path).unwrap();
        let places = Places {
            home: Some(here("/users/someone")),
            drives: vec![here("/data")],
            closed: vec![],
        };
        for (path, wide) in [
            ("/", true),
            ("/users", true),
            ("/users/someone", true),
            ("/data", true),
            ("/data/project", false),
            ("/users/someone/project", false),
        ] {
            assert_eq!(places.wide(&here(path)), wide, "{path}");
        }
    }
}
