//! Where the user's folders are, and paths as Python's `pathlib` and `os.path` read them.

use std::{
    collections::HashMap,
    env,
    ffi::{OsStr, OsString},
    fs,
    os::unix::ffi::OsStrExt as _,
    path::{Path, PathBuf},
};

/// The names of Jarvis's folders: the terminal client's and the host's.
const APPS: [&str; 2] = ["jarvis", "jarvis-host"];

/// The system's own, which no file operation may reach.
pub const SYSTEM: [&str; 4] = ["/proc", "/sys", "/dev", "/run"];

/// The folders the settings depend on.
#[derive(Clone, Debug)]
pub struct Folders {
    pub home: PathBuf,
    pub config: PathBuf,
    pub state: PathBuf,
    pub data: PathBuf,
}

impl Folders {
    /// The folders of the user who runs this, or `None` without a home folder.
    pub fn of_user() -> Option<Self> {
        let home = env::home_dir().filter(|home| home.is_absolute())?;
        let given = |name: &str, usual: &str| {
            let folder = env::var_os(name).map(PathBuf::from);
            folder
                .filter(|folder| folder.is_absolute())
                .unwrap_or_else(|| home.join(usual))
        };
        Some(Self {
            config: given("XDG_CONFIG_HOME", ".config"),
            state: given("XDG_STATE_HOME", ".local/state"),
            data: given("XDG_DATA_HOME", ".local/share"),
            home,
        })
    }

    /// Jarvis's own folders, which no file operation may reach.
    pub fn protected(&self) -> Vec<PathBuf> {
        let of = |app: &str| [self.state.join(app), self.config.join(app)];
        APPS.iter().flat_map(|app| of(app)).collect()
    }
}

/// A path as `pathlib` writes it: one slash between its parts, and none that is `.`.
pub fn pure(path: &str) -> String {
    let root = match path.bytes().take_while(|&byte| byte == b'/').count() {
        0 => "",
        2 => "//",
        _ => "/",
    };
    let parts: Vec<_> = path
        .split('/')
        .filter(|part| !matches!(*part, "" | "."))
        .collect();
    match (root, parts.is_empty()) {
        ("", true) => ".".into(),
        _ => format!("{root}{}", parts.join("/")),
    }
}

/// Whether a path names a file with this ending, whatever its case.
pub fn ends_in(path: &str, ending: &str) -> bool {
    let name = path.rsplit('/').next().unwrap_or_default();
    let stem = name.len().checked_sub(ending.len());
    // As `pathlib`, which sees no ending in `.pth`.
    stem.is_some_and(|stem| {
        stem > 0
            && name.is_char_boundary(stem)
            && name[stem..].eq_ignore_ascii_case(ending)
            && !name[..stem].bytes().all(|byte| byte == b'.')
    })
}

/// `~` and `~name` as the shell reads them. `None` when that user is not known.
pub fn expanded(path: &str, home: &Path) -> Option<PathBuf> {
    let Some(rest) = path.strip_prefix('~') else {
        return Some(path.into());
    };
    let (user, below) = rest.split_once('/').unwrap_or((rest, ""));
    let folder = if user.is_empty() {
        home.to_owned()
    } else {
        let users = fs::read_to_string("/etc/passwd").ok()?;
        let line = users
            .lines()
            .find(|line| line.split(':').next() == Some(user))?;
        line.split(':').nth(5)?.into()
    };
    Some(folder.join(below.trim_start_matches('/')))
}

/// A path with every link in it followed, though it may not exist, as `os.path.realpath`.
///
/// It goes by bytes: a folder's name need not be text, and one read otherwise would hide a link.
pub fn real(path: &Path) -> PathBuf {
    enum Ahead {
        Part(OsString),
        /// All of the link's target is read.
        EndOf(PathBuf),
    }
    let parts = |path: &Path| -> Vec<Ahead> {
        let parts = path.as_os_str().as_bytes().split(|&byte| byte == b'/');
        let part = |part: &[u8]| Ahead::Part(OsStr::from_bytes(part).to_owned());
        parts.rev().map(part).collect()
    };
    let mut ahead = parts(path);
    let mut found = PathBuf::from("/");
    // Where each link led, and `None` while its target is read: a link met again then is a loop.
    let mut links: HashMap<PathBuf, Option<PathBuf>> = HashMap::new();
    while let Some(next) = ahead.pop() {
        let part = match next {
            Ahead::EndOf(link) => {
                links.insert(link, Some(found.clone()));
                continue;
            }
            Ahead::Part(part) => part,
        };
        match part.as_bytes() {
            b"" | b"." => continue,
            b".." => {
                found.pop();
                continue;
            }
            _ => {}
        }
        let way = found.join(&part);
        if let Some(led) = links.get(&way) {
            found = led.clone().unwrap_or(way);
            continue;
        }
        let Ok(target) = fs::read_link(&way) else {
            found = way;
            continue;
        };
        if target.is_absolute() {
            found = PathBuf::from("/");
        }
        links.insert(way.clone(), None);
        ahead.push(Ahead::EndOf(way));
        ahead.extend(parts(&target));
    }
    found
}
