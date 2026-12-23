//! The plugins the user enabled: fetched with Git, held for some days, looked through, and brought
//! up to date (docs/adr/0027).
//!
//! Only their guides are ever used, and `jarvis-tools-guides` reads those. Nothing of a repository
//! is run: Git is the only program here, and it gets the settings and variables of
//! `contracts/plugins.json` alone. A repository is downloaded beside the one that is there and
//! takes its place whole, so what is read is the old one or the new one.

mod change;
mod fetch;
mod git;
mod heads;
mod install;
mod list;
mod review;
mod sync;

use std::{
    collections::HashMap,
    fmt,
    fs::{self, File},
    io,
    os::unix::ffi::OsStrExt as _,
    path::{Path, PathBuf},
    sync::LazyLock,
    time::{SystemTime, UNIX_EPOCH},
};

use jarvis_system::folder;
use jarvis_tools_guides::{
    market::{MARKETPLACES, SOURCES},
    text::tidy,
};
use rustix::{
    fs::{FlockOperation, flock},
    io::Errno,
};
use serde::Deserialize;
use serde_json::{Map, Value};
use unicode_properties::{GeneralCategory, UnicodeGeneralCategory as _};

pub use self::{
    change::{Action, Change},
    install::{Installed, is_plugin},
    list::{Listed, ListedPlugin, ignored_of, inventory, notes, repositories, skills_of},
    review::{Reviewed, Waiting, is_wrong},
    sync::of_update,
};
use self::{git::Git, heads::Heads};
use crate::{contract::filled, files, lifecycle::Audit, place::Place, python::reason, ways::Ways};

/// `contracts/plugins.json`.
static KNOWS: LazyLock<Knows> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/plugins.json"))
        .expect("contracts/plugins.json is what this was built with")
});

#[derive(Deserialize)]
struct Knows {
    git: GitGets,
    limits: Limits,
    /// What a plugin may hold that is never used.
    ignored: Vec<String>,
    /// The first and the last of the letters that print as nothing, in hexadecimal.
    blank: Vec<(String, String)>,
    said: HashMap<String, String>,
}

/// What Git is told and given.
#[derive(Deserialize)]
struct GitGets {
    /// What starts it: it ends with this program, and gets so much memory and no more.
    started_by: Vec<String>,
    settings: Vec<String>,
    /// The user's variables it may have.
    inherited: Vec<String>,
    environment: HashMap<String, String>,
    /// For a question it answers without the server.
    local: HashMap<String, String>,
    /// Names the tree that a checkout takes the attributes of the files from.
    attributes_of: String,
    /// Names the folder that a repository is not looked for in, nor above it.
    not_above: String,
    clone: Vec<String>,
    deepen: Vec<String>,
    /// Has it say one `.` for each file and folder of a commit.
    files: Vec<String>,
    text_diff: Vec<String>,
    /// The tree without files, by the length of its name.
    empty_tree: HashMap<String, String>,
}

#[derive(Deserialize)]
struct Limits {
    clone_s: u64,
    git_s: u64,
    git_bytes: u64,
    /// So many commits come with a clone, so many more at a time, and never more than the last.
    first_history: u32,
    more_history: u32,
    most_history: u32,
    clone_bytes: u64,
    nested_folders: usize,
    files: usize,
    record_bytes: usize,
    heads: usize,
    repositories: usize,
    audited_files: usize,
    review: usize,
    other_files: usize,
    reason: usize,
    accept: usize,
    doctor_notes: usize,
}

/// The sentence `name` about these things.
pub fn say(name: &str, about: &[(&str, &str)]) -> String {
    filled(&KNOWS.said[name], about)
}

/// How many letters of a change are shown, and how many files that are no guides are named.
pub fn most_shown() -> (usize, usize) {
    (KNOWS.limits.review, KNOWS.limits.other_files)
}

/// Why something was not done.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Trouble {
    /// The user stopped it.
    Stopped,
    /// A commit is not on the branch of its repository.
    OffBranch(String),
    Because(String),
}

impl fmt::Display for Trouble {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Stopped => to.write_str(&crate::contract::of_updates("interrupted", &[])),
            Self::OffBranch(why) | Self::Because(why) => to.write_str(why),
        }
    }
}

impl std::error::Error for Trouble {}

impl From<io::Error> for Trouble {
    fn from(why: io::Error) -> Self {
        Self::Because(reason(&why))
    }
}

/// The contract's sentence `name` about these things, as why something was not done.
fn because(name: &str, about: &[(&str, &str)]) -> Trouble {
    Trouble::Because(say(name, about))
}

/// `[plugins]` of the settings, as far as it matters here.
#[derive(Clone, Deserialize)]
struct Settings {
    marketplaces: Vec<String>,
    /// `plugin@marketplace`.
    enabled: Vec<String>,
    auto_update: bool,
    cooldown_days: u32,
}

impl Settings {
    fn of(values: &Map<String, Value>) -> Result<Self, Trouble> {
        let settings = serde_json::from_value(values["plugins"].clone());
        settings.map_err(|why| Trouble::Because(why.to_string()))
    }
}

/// The folder that the plugins are kept in.
fn root(values: &Map<String, Value>) -> PathBuf {
    Path::new(values["data_dir"].as_str().unwrap_or_default()).join("plugins")
}

/// What the plugins are kept with.
pub struct With<'a> {
    pub place: &'a Place,
    /// The settings.
    pub values: &'a Map<String, Value>,
    pub ways: &'a mut dyn Ways,
    pub audit: Audit<'a>,
    /// The time, in seconds.
    pub clock: &'a dyn Fn() -> f64,
    /// How large a repository may be.
    pub most_bytes: u64,
}

impl<'a> With<'a> {
    pub fn now(
        place: &'a Place,
        values: &'a Map<String, Value>,
        ways: &'a mut dyn Ways,
        audit: Audit<'a>,
    ) -> Self {
        Self {
            place,
            values,
            ways,
            audit,
            clock: &now,
            most_bytes: KNOWS.limits.clone_bytes,
        }
    }
}

fn now() -> f64 {
    let since = SystemTime::now().duration_since(UNIX_EPOCH);
    since.map_or(0.0, |since| since.as_secs_f64())
}

/// The plugins that were downloaded, with every other program of Jarvis kept out until this is
/// dropped.
pub struct Downloads<'a> {
    git: Git<'a>,
    settings: Settings,
    root: PathBuf,
    heads: Heads,
    audit: Audit<'a>,
    clock: &'a dyn Fn() -> f64,
    most_bytes: u64,
    _alone: File,
}

impl<'a> Downloads<'a> {
    /// Begins to work on them, and first puts right what a program left that ended in the middle.
    ///
    /// # Errors
    ///
    /// Another program does, or they cannot be locked.
    pub fn begin(with: With<'a>) -> Result<Self, Trouble> {
        let alone = alone(with.place)?.ok_or_else(|| because("busy", &[]))?;
        let root = root(with.values);
        recover(&root);
        sweep(&root);
        Ok(Self {
            git: Git { ways: with.ways },
            settings: Settings::of(with.values)?,
            heads: Heads::load(&root),
            root,
            audit: with.audit,
            clock: with.clock,
            most_bytes: with.most_bytes,
            _alone: alone,
        })
    }

    /// Whether any plugin is enabled. Nothing is fetched without one.
    pub fn is_used(values: &Map<String, Value>) -> bool {
        Settings::of(values).is_ok_and(|settings| !settings.enabled.is_empty())
    }

    /// How long a commit waits, in seconds.
    fn wait(&self) -> f64 {
        f64::from(self.settings.cooldown_days) * 86_400.0
    }

    fn save_heads(&mut self) -> Result<(), Trouble> {
        let saved = self.heads.save(&self.root);
        saved.map_err(|why| because("not_recorded", &[("why", &reason(&why))]))
    }

    fn record(&self, event: Map<String, Value>) {
        (self.audit)("plugin", event);
    }
}

/// The fields of an event of the audit log.
fn fields(about: &[(&str, &str)]) -> Map<String, Value> {
    let each = about.iter();
    each.map(|(name, value)| ((*name).to_owned(), (*value).into()))
        .collect()
}

/// Takes the lock of the plugins. `None` while another program has it.
fn alone(place: &Place) -> Result<Option<File>, Trouble> {
    folder::make(Path::new(&place.state))?;
    let file = files::lock_file(&format!("{}/plugins.lock", place.state))?;
    match flock(&file, FlockOperation::NonBlockingLockExclusive) {
        Ok(()) => Ok(Some(file)),
        Err(Errno::WOULDBLOCK) => Ok(None),
        Err(why) => Err(io::Error::from(why).into()),
    }
}

/// The folders in the plugins' folder that hold repositories. A link is none.
fn kinds(root: &Path) -> impl Iterator<Item = PathBuf> {
    let kinds = [MARKETPLACES, SOURCES].map(|kind| root.join(kind));
    kinds.into_iter().filter(|kind| is_folder(kind))
}

fn is_folder(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok_and(|found| found.is_dir())
}

fn is_there(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok()
}

/// Puts back a repository that was lost between the two steps of a swap ([`fetch::swap`]).
fn recover(root: &Path) {
    for kind in kinds(root) {
        for old in fs::read_dir(&kind).into_iter().flatten().flatten() {
            let name = old.file_name();
            let name = name.as_bytes().strip_prefix(b".");
            let Some(name) = name.and_then(|name| name.strip_suffix(b".old")) else {
                continue;
            };
            let place = kind.join(std::ffi::OsStr::from_bytes(name));
            if is_folder(&old.path()) && !is_there(&place) {
                let _ = fs::rename(old.path(), place);
            }
        }
    }
}

/// What the name of a folder begins with that is not in its place yet.
const NEW: &str = ".new-";

/// Removes what programs left that ended before their work did, Python's `.….partial` too.
fn sweep(root: &Path) {
    let all = Some(root).filter(|root| is_folder(root)).map(fs::read_dir);
    let halves = all.into_iter().flatten().flatten().flatten();
    for half in halves.filter(|half| heads::is_half(&half.file_name())) {
        let _ = fs::remove_file(half.path());
    }
    for kind in kinds(root) {
        for left in fs::read_dir(&kind).into_iter().flatten().flatten() {
            let name = left.file_name();
            let name = name.as_bytes();
            let is_left = name.starts_with(NEW.as_bytes())
                || (name.starts_with(b".") && name.ends_with(b".partial"));
            if is_left && is_folder(&left.path()) {
                folder::remove(&left.path());
            }
        }
    }
}

/// Puts back what an update lost that was cut short, before the guides of enabled plugins are read.
pub fn mend(place: &Place, values: &Map<String, Value>) {
    if Downloads::is_used(values) {
        recover_alone(place, &root(values));
    }
}

/// Puts back what was lost, unless another program is at work on the plugins.
fn recover_alone(place: &Place, root: &Path) {
    if let Ok(Some(_alone)) = alone(place) {
        recover(root);
    }
}

/// A text with a `?` for each letter that a terminal would act on or that nobody sees. What a
/// repository or its server says is shown to people, and must neither steer their terminal nor hide.
fn shown(text: &str) -> String {
    static BLANK: LazyLock<Vec<(u32, u32)>> = LazyLock::new(|| {
        let code = |code: &str| u32::from_str_radix(code, 16).unwrap_or_default();
        let blank = KNOWS.blank.iter();
        blank.map(|(low, high)| (code(low), code(high))).collect()
    });
    let hides = |letter: char| {
        let code = u32::from(letter);
        !matches!(letter, '\n' | '\t')
            && (matches!(
                letter.general_category(),
                GeneralCategory::Control
                    | GeneralCategory::Format
                    | GeneralCategory::LineSeparator
                    | GeneralCategory::ParagraphSeparator
            ) || BLANK
                .iter()
                .any(|(low, high)| (low..=high).contains(&&code)))
    };
    text.chars()
        .map(|letter| if hides(letter) { '?' } else { letter })
        .collect()
}

/// Why something went wrong, on one line that is not too long.
fn short(why: &str) -> String {
    tidy(why, KNOWS.limits.reason)
}

/// The lines of a text, as Python finds them.
pub fn lines(text: &str) -> Vec<&str> {
    crate::python::lines(text)
}

/// The start of a commit's name, as it is shown.
pub fn start_of(commit: &str) -> &str {
    commit.get(..12).unwrap_or(commit)
}
