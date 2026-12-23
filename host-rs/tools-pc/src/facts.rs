//! What Python and Rust must agree on about files and commands, from `contracts/files.json`,
//! `shell.json` and `coding.json`.

use std::{
    collections::{BTreeMap, HashMap},
    path::PathBuf,
    sync::LazyLock,
};

use jarvis_tools_web::facts::fill;
use serde::Deserialize;

pub static FILES: LazyLock<Files> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/files.json"))
        .expect("contracts/files.json holds every fact")
});

pub static SHELL: LazyLock<Shell> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/shell.json"))
        .expect("contracts/shell.json holds every fact")
});

pub static CODING: LazyLock<Coding> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../contracts/coding.json"))
        .expect("contracts/coding.json holds every fact")
});

#[derive(Deserialize)]
pub struct Files {
    pub names: Names,
    pub limits: Limits,
    /// Folders that a search passes over, next to those of version control.
    pub skipped: Vec<String>,
    /// The ends of the names of picture files, without the dot.
    pub pictures: Vec<String>,
    /// What the second profile opens in place of its settings'.
    pub sandbox: Opened,
    /// Words by what they are about, then by name.
    #[serde(flatten)]
    said: HashMap<String, HashMap<String, String>>,
}

/// The folders that the file tools open, as `[files]` has them.
#[derive(Clone, Debug, Default, Deserialize)]
pub struct Opened {
    pub read_roots: Vec<String>,
    pub write_roots: Vec<String>,
    /// Names and paths that stay shut all the same.
    #[serde(default)]
    pub deny: Vec<String>,
    pub hidden_allow: Vec<String>,
    /// Jarvis's own folder.
    pub workspace: String,
}

/// Seconds end in `_s`, sizes in `_bytes`. The rest are counts and characters.
#[derive(Clone, Debug, Deserialize)]
pub struct Limits {
    pub entries: usize,
    pub scanned: usize,
    pub read_bytes: u64,
    pub least_room: i64,
    pub search_files: usize,
    pub search_file_bytes: u64,
    pub search_bytes: u64,
    pub search_s: f64,
    pub search_depth: usize,
    pub search_shown: usize,
    pub search_most: usize,
    pub match_width: usize,
    pub snippet: usize,
    pub open_repeats: usize,
    pub wide_repeat: u64,
}

/// Patterns of names that hold something private.
#[derive(Deserialize)]
pub struct Names {
    /// Names that nothing else uses.
    pub credential: Vec<String>,
    pub credential_data: Data,
    /// Names that ordinary files of a project have too.
    pub secret: Vec<String>,
    /// Folders below the user's own.
    pub secret_paths: Vec<String>,
    pub version_control: Vec<String>,
}

/// Data files that hold logins by their usual names. A page or a script may well be called that.
#[derive(Deserialize)]
pub struct Data {
    names: Vec<String>,
    before: Vec<String>,
    between: Vec<String>,
    /// Those that also name a dialog or a translation, so only the name itself counts.
    alone: Vec<String>,
    endings: Vec<String>,
    others: Vec<String>,
}

impl Data {
    pub fn patterns(&self) -> Vec<String> {
        let mut patterns = self.others.clone();
        for ending in &self.endings {
            patterns.extend(self.alone.iter().map(|name| format!("{name}.{ending}")));
            for name in &self.names {
                for before in &self.before {
                    let named = |between: &String| format!("{before}{name}{between}{ending}");
                    patterns.extend(self.between.iter().map(named));
                }
            }
        }
        patterns
    }
}

/// One of the texts that Python says as well.
pub fn say(about: &str, what: &str, with: &[(&str, &str)]) -> String {
    fill(&FILES.said[about][what], with)
}

/// Why something about `path` is refused.
pub fn refused(why: &str, path: &str) -> String {
    say("refused", why, &[("path", path)])
}

/// How the user's own shell commands are run.
#[derive(Deserialize)]
pub struct Shell {
    pub programs: Programs,
    /// Where a command finds its programs.
    pub path: String,
    /// What the journal calls a scope.
    pub description: String,
    /// Characters kept for what is said around the output.
    pub headroom: usize,
    said: HashMap<String, String>,
}

#[derive(Deserialize)]
pub struct Programs {
    pub setpriv: String,
    pub env: String,
    pub sh: String,
}

/// One of the texts about a command.
pub fn say_shell(what: &str, with: &[(&str, &str)]) -> String {
    fill(&SHELL.said[what], with)
}

/// The sandbox of a project's commands.
#[derive(Deserialize)]
pub struct Coding {
    /// How `bwrap` closes it off.
    pub sandbox: Vec<String>,
    /// What of the system it shows.
    pub system: Vec<Vec<String>>,
    /// Its own empty home.
    pub home: PathBuf,
    pub environment: BTreeMap<String, String>,
    /// Of the commits that a command makes.
    pub email: String,
    /// On one path, as in Linux itself.
    pub most_links: usize,
    pub git: Git,
    pub fence: Fence,
    pub background: Background,
    said: HashMap<String, String>,
}

/// What in a git folder can make git run a program.
#[derive(Deserialize)]
pub struct Git {
    pub files: Vec<String>,
    pub folders: Vec<String>,
}

/// What keeps a command from this PC's own services. The system's Python puts it up, inside.
#[derive(Deserialize)]
pub struct Fence {
    /// Starts `bwrap` so that the script hears when it is gone: with a pipe whose writing end the
    /// outer `bwrap` alone holds. The number of the other end becomes the script's last argument.
    pub held: Vec<String>,
    pub python: String,
    /// The version of Landlock that it needs.
    pub landlock: u32,
    /// The TCP ports that a command may connect to.
    pub ports: Vec<u16>,
    /// How it ends when it could not be put up.
    pub failed: i32,
    pub script: Vec<String>,
}

/// Commands that go on in the background.
#[derive(Deserialize)]
pub struct Background {
    /// Where one is told to listen.
    pub host: String,
    /// How long a new one may take to listen or end.
    pub settle_s: f64,
    /// How often it is looked at after that.
    pub watch_s: f64,
    /// How much of its output is kept, from the start.
    pub kept_bytes: usize,
    #[serde(flatten)]
    said: HashMap<String, String>,
}

/// One of the texts about a command in the background.
pub fn say_background(what: &str, with: &[(&str, &str)]) -> String {
    fill(&CODING.background.said[what], with)
}

/// One of the texts about a project's command.
pub fn say_coding(what: &str, with: &[(&str, &str)]) -> String {
    fill(&CODING.said[what], with)
}

/// A reason as a sentence of its own.
pub fn said(why: &str) -> String {
    let mut chars = why.chars();
    let first = chars.next().map(|first| first.to_ascii_uppercase());
    first.into_iter().chain(chars).chain(['.']).collect()
}
