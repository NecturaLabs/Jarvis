//! Whether a Rust program of Jarvis can be used: `jarvisctl doctor` says so of each, and `jarvis-web`
//! of the engine it starts.

use std::{
    collections::HashMap,
    fs,
    path::{Component, Path, PathBuf},
    process::Command,
    time::Duration,
};

use jarvis_program::build::{HOST, digest};
use jarvis_settings::folders::expanded;
use jarvis_system::ran::Ran;

use crate::builds::is_intact;

/// For a program to say which version it is.
const SAYS: Duration = Duration::from_secs(10);
/// On one path, as in Linux itself.
const MOST_LINKS: usize = 40;
/// Where a checkout has the programs that were built in it or put there.
pub const BUILT: &str = "host-rs/target/release";

/// The digest of the sources each checkout has now, worked out once.
pub type Digests = HashMap<PathBuf, Option<String>>;

/// Why a program cannot be used.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Unusable {
    Missing,
    /// It is not what was put there.
    Damaged,
    /// It does not say what it is.
    Fails,
    /// It is another program, or speaks another protocol.
    Other,
    /// It was built from other sources than this checkout has now.
    Old(PathBuf),
}

impl Unusable {
    /// One word for the log.
    pub fn word(&self) -> &'static str {
        match self {
            Self::Missing => "missing",
            Self::Damaged => "damaged",
            Self::Fails => "fails",
            Self::Other => "other",
            Self::Old(_) => "old",
        }
    }
}

/// The program that is started: the one the settings name, or the checkout's own.
pub fn place(checkout: &Path, home: &Path, name: &str, set: &str) -> PathBuf {
    match set {
        "" => checkout.join(BUILT).join(name),
        set => expanded(set, home).unwrap_or_else(|| set.into()),
    }
}

/// Why the program at `path` cannot be used as `name`, which speaks `protocol`.
pub fn problem(path: &Path, name: &str, protocol: u64, digests: &mut Digests) -> Option<Unusable> {
    if !path.is_file() {
        return Some(Unusable::Missing);
    }
    if !is_intact(path) {
        return Some(Unusable::Damaged); // and so it is not started, not even to say what it is
    }
    let ran = Ran::of(Command::new(path).arg("--version").env_clear(), SAYS);
    let ran = ran.ok().filter(Ran::succeeded).map(|ran| ran.text());
    let said: Vec<_> = ran
        .iter()
        .flat_map(|text| text.split_whitespace())
        .collect();
    let protocol = protocol.to_string();
    match *said {
        [] => return Some(Unusable::Fails),
        [one, _, "protocol", number, ..] if one == name && number == protocol => {}
        _ => return Some(Unusable::Other),
    }
    for checkout in checkouts_of(path) {
        let now = digests.entry(checkout.clone());
        let now = now.or_insert_with(|| digest(&checkout, &HOST).ok());
        let is_current =
            matches!(said.get(4..6), Some(["sources", of]) if Some(*of) == now.as_deref());
        if !is_current {
            return Some(Unusable::Old(checkout));
        }
    }
    None
}

/// The checkouts of Jarvis that a path lies in. A link can lead from one into another, or out of all
/// of them, and hides neither side.
pub fn checkouts_of(path: &Path) -> Vec<PathBuf> {
    let mut found = Vec::new();
    let real = fs::canonicalize(path).unwrap_or_else(|_| path.to_owned());
    for way in ways(path).into_iter().chain([real]) {
        let is_checkout = |one: &&Path| one.join("host-rs/Cargo.toml").is_file();
        let checkout = way.ancestors().skip(1).find(is_checkout);
        if let Some(checkout) = checkout.filter(|one| !found.contains(&one.to_path_buf())) {
            found.push(checkout.to_owned());
        }
    }
    found
}

/// The path as it is named, and again after each link on it.
fn ways(path: &Path) -> Vec<PathBuf> {
    let whole = std::path::absolute(path).unwrap_or_else(|_| path.to_owned());
    let mut ways = vec![without_steps_back(&whole)];
    for _ in 1..MOST_LINKS {
        let way = &ways[ways.len() - 1];
        let mut upper: Vec<_> = way.ancestors().collect();
        upper.reverse();
        let Some(link) = upper.into_iter().find(|one| one.is_symlink()) else {
            break;
        };
        let (Ok(to), Ok(rest)) = (fs::read_link(link), way.strip_prefix(link)) else {
            break;
        };
        let parent = link.parent().unwrap_or(link);
        let mut next = parent.join(to);
        if rest != Path::new("") {
            next.push(rest);
        }
        ways.push(without_steps_back(&next));
    }
    ways
}

/// A path without `.` and `..`, each of which takes the name before it away.
fn without_steps_back(path: &Path) -> PathBuf {
    let mut whole = PathBuf::new();
    for part in path.components() {
        match part {
            Component::ParentDir => {
                whole.pop();
            }
            Component::CurDir => {}
            part => whole.push(part),
        }
    }
    whole
}
