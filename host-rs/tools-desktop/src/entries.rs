//! The programs installed on this PC, read from their desktop entries (the freedesktop.org Desktop
//! Entry Specification).
//!
//! A program is started as Omarchy's menu does, with `uwsm-app -- <entry id>`, and its window is known by
//! the entry's `StartupWMClass`, or else by the entry id. An entry in the user's own folder hides one of
//! the same id from the system's.

use std::{
    cell::OnceCell,
    collections::{BTreeMap, HashMap, HashSet},
    path::{Path, PathBuf},
    sync::LazyLock,
};

use jarvis_tools_web::text::{cut, is_space, one_line};
use regex::Regex;
use serde::{Deserialize, Serialize};

use crate::{
    facts::{FACTS, expression},
    files::{below, small},
    text::{folded, strip},
};

const ENDING: &str = ".desktop";
const SECTION: &str = "Desktop Entry";
/// The section whose values hold for every other.
const DEFAULTS: &str = "DEFAULT";

static RUNNER: LazyLock<Regex> = LazyLock::new(|| expression(&FACTS.games.runner));

/// How a program is started, and how its windows are known.
#[derive(Clone, Debug, PartialEq, Eq, Deserialize, Serialize)]
pub struct Program {
    pub command: Vec<String>,
    /// A regular expression for the class of its windows, whatever its capitals.
    pub window: String,
}

impl Program {
    /// Starts `command`. Nothing for what the settings would not take either.
    pub fn new(command: &[&str], window: String) -> Option<Self> {
        let limits = &FACTS.limits;
        let started = FACTS.launch.iter().map(String::as_str);
        let command: Vec<_> = started.chain(command.iter().copied()).collect();
        let fits = |text: &str, limit| {
            !text.is_empty() && text.chars().count() <= limit && !text.contains(is_control)
        };
        let taken =
            fits(&window, limits.pattern) && command.iter().all(|part| fits(part, limits.argument));
        taken.then(|| Self {
            command: command.into_iter().map(ToOwned::to_owned).collect(),
            window,
        })
    }
}

fn is_control(c: char) -> bool {
    c < ' ' || c == '\u{7f}'
}

/// `re.escape`.
fn escaped(text: &str) -> String {
    let mut written = String::with_capacity(text.len());
    for c in text.chars() {
        if "()[]{}?*+-|^$\\.&~# \t\n\r\u{b}\u{c}".contains(c) {
            written.push('\\');
        }
        written.push(c);
    }
    written
}

/// Each installed program that a menu shows, by its name in small letters.
pub fn installed(folders: &[PathBuf]) -> BTreeMap<String, Program> {
    let mut seen = HashSet::new();
    let mut programs = BTreeMap::new();
    for folder in folders {
        for path in below(folder, ENDING) {
            let id = id_of(folder, &path);
            if !seen.insert(id.clone()) {
                continue;
            }
            if seen.len() > FACTS.limits.entries {
                return programs;
            }
            if let Some((name, program)) = shown(&path, &id) {
                programs.entry(name).or_insert(program);
            }
        }
    }
    programs
}

/// The entry's place below its folder, with a hyphen for each folder on the way.
fn id_of(folder: &Path, path: &Path) -> String {
    let place = path.strip_prefix(folder).unwrap_or(path);
    let parts: Vec<_> = place.iter().map(|part| part.to_string_lossy()).collect();
    parts.join("-")
}

/// One entry's program, unless it is hidden, unreadable or no application.
fn shown(path: &Path, id: &str) -> Option<(String, Program)> {
    path.to_str()?; // it could not be started by a name with other characters in it
    let entry = Entry::read(path)?;
    let hidden = |key| strip(entry.get(key)).to_lowercase() == "true";
    let name = one_line(entry.get("Name"));
    if strip(entry.get("Type")) != "Application"
        || hidden("NoDisplay")
        || hidden("Hidden")
        || name.is_empty()
    {
        return None;
    }
    let stem = id.strip_suffix(ENDING).unwrap_or(id);
    let class = strip(entry.get("StartupWMClass"));
    let classes = if class.is_empty() {
        [stem, last_part(stem)]
    } else {
        [class, class]
    };
    let classes = classes.into_iter().filter(|name| !name.is_empty());
    let mut classes: Vec<_> = classes.map(escaped).collect();
    classes.sort();
    classes.dedup();
    let program = Program::new(&[id], format!("^(?:{})$", classes.join("|")))?;
    Some((cut(name, FACTS.limits.name).to_lowercase(), program))
}

/// "Nautilus" of "org.gnome.Nautilus".
fn last_part(name: &str) -> &str {
    name.rsplit_once('.').map_or(name, |(_, last)| last)
}

/// What is known of the installed programs' windows, read once: when it is asked for, or before.
pub struct Programs<'a> {
    folders: &'a [PathBuf],
    read: OnceCell<HashMap<String, bool>>,
}

impl<'a> Programs<'a> {
    pub fn new(folders: &'a [PathBuf]) -> Self {
        Self {
            folders,
            read: OnceCell::new(),
        }
    }

    /// Reads it now, which takes a while, so that no answer has to wait for it later.
    pub fn read(&self) {
        self.known();
    }

    fn known(&self) -> &HashMap<String, bool> {
        self.read.get_or_init(|| self.look())
    }

    /// Whether the program whose windows have this class is a game: one in the `Game` category, or one
    /// that Wine or Steam starts. Nothing when no entry has it, those that no menu shows included.
    pub fn is_game(&self, class: &str) -> Option<bool> {
        self.known().get(&folded(class)).copied()
    }

    fn look(&self) -> HashMap<String, bool> {
        let mut games = HashMap::new();
        let all = self.folders.iter().flat_map(|folder| below(folder, ENDING));
        for path in all.take(FACTS.limits.entries) {
            let Some(entry) = Entry::read(&path) else {
                continue;
            };
            let stem = path.file_stem().unwrap_or_default().to_string_lossy();
            let game = entry
                .get("Categories")
                .split(';')
                .any(|name| name == "Game")
                || RUNNER.is_match(&folded(entry.get("Exec")));
            let class = strip(entry.get("StartupWMClass"));
            for class in [&stem, last_part(&stem), class] {
                *games.entry(folded(class)).or_insert(false) |= game;
            }
        }
        games
    }
}

/// The `[Desktop Entry]` section of a file, with what a `[DEFAULT]` one adds.
#[derive(Default)]
struct Entry {
    values: HashMap<String, String>,
    defaults: HashMap<String, String>,
}

impl Entry {
    fn read(path: &Path) -> Option<Self> {
        let content = small(path, FACTS.limits.entry_bytes)?;
        Self::parse(&String::from_utf8_lossy(&content))
    }

    fn get(&self, key: &str) -> &str {
        let value = self.values.get(key).or_else(|| self.defaults.get(key));
        value.map_or("", String::as_str)
    }

    /// Reads the file as Python's `configparser` does. A line that is no section, value or comment
    /// spoils the whole file, and an indented one goes on with the value above it.
    fn parse(text: &str) -> Option<Self> {
        let text = text.replace("\r\n", "\n").replace('\r', "\n");
        let mut sections: HashMap<&str, HashMap<&str, Vec<&str>>> = HashMap::new();
        let mut section: Option<&str> = None;
        let mut key: Option<&str> = None;
        let mut depth = 0;
        for line in text.split('\n') {
            let clean = strip(line);
            let value = || Some((section?, key?));
            if clean.is_empty() || clean.starts_with(['#', ';']) {
                if let Some((section, key)) = value().filter(|_| clean.is_empty()) {
                    sections
                        .entry(section)
                        .or_default()
                        .entry(key)
                        .or_default()
                        .push("");
                }
                continue;
            }
            let indent = line.chars().take_while(|c| is_space(*c)).count();
            if let Some((section, key)) = value().filter(|_| indent > depth) {
                sections
                    .entry(section)
                    .or_default()
                    .entry(key)
                    .or_default()
                    .push(clean);
                continue;
            }
            depth = indent;
            if let Some(header) = header(clean) {
                sections.entry(header).or_default();
                (section, key) = (Some(header), None);
                continue;
            }
            let (name, value) = clean.split_once(['=', ':'])?;
            let name = name.trim_end_matches(is_space);
            if name.is_empty() {
                return None;
            }
            let values = sections.entry(section?).or_default();
            values.insert(name, vec![strip(value)]);
            key = Some(name);
        }
        let mut whole = |name| {
            let values = sections.remove(name)?.into_iter();
            Some(values.map(|(key, lines)| {
                let value = lines.join("\n");
                (key.to_owned(), value.trim_end_matches(is_space).to_owned())
            }))
        };
        Some(Self {
            values: whole(SECTION)?.collect(),
            defaults: whole(DEFAULTS).map(Iterator::collect).unwrap_or_default(),
        })
    }
}

/// The name between the first bracket of a line and its last.
fn header(line: &str) -> Option<&str> {
    let (name, _) = line.strip_prefix('[')?.rsplit_once(']')?;
    (!name.is_empty()).then_some(name)
}
