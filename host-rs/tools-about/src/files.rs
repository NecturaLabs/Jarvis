//! Jarvis's own settings files: the only ones that are read here, each by its name.

use std::{
    fs::File,
    io::{self, Read as _},
    path::{Path, PathBuf},
    sync::LazyLock,
};

use jarvis_services::reason;
use jarvis_settings::{folders::real, words::strip};
use jarvis_system::{file::open_folder, names::folded};
use jarvis_tools_pc::boundary::Boundary;
use regex::Regex;
use rustix::fs::{Mode, OFlags, openat};
use serde::{Deserialize, Serialize};

use crate::{
    hide,
    told::{TOLD, of_file},
};

const SETTINGS: &str = "config";

/// A line `[section]`, with the empty lines around it.
static HEADING: LazyLock<Regex> = LazyLock::new(|| {
    let space = r"[\s\x1c-\x1f]";
    let heading = format!(r"(?m)^{space}*\[([^\]\n]+)\]{space}*$");
    Regex::new(&heading).expect("a fixed pattern")
});

/// Where the files lie, and which of them the user keeps shut.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Files {
    /// The folder of the settings in use.
    pub config: PathBuf,
    /// That of the first profile, which holds the second one's.
    pub live_config: PathBuf,
    /// The folder of the second profile's settings when it is in use.
    pub sandbox_config: Option<PathBuf>,
    /// The folder of the user's systemd units.
    pub units: PathBuf,
    /// The run config that is served, and nothing when the model server is another computer's.
    pub run_config: Option<PathBuf>,
    /// What no file tool opens. Jarvis's own folder for settings is shut in it, too, and is opened here
    /// for these files alone.
    pub boundary: Boundary,
    /// How many letters an answer may have.
    pub letters: usize,
}

/// Why a file is not read, for the model.
#[derive(Debug, PartialEq)]
pub struct Unread {
    pub why: String,
    /// Whether words of the file are in it, which are data.
    pub is_data: bool,
}

impl From<String> for Unread {
    fn from(why: String) -> Self {
        Self {
            why,
            is_data: false,
        }
    }
}

impl Files {
    /// Every file by its name.
    fn all(&self) -> Vec<(&'static str, PathBuf)> {
        let own = |name| self.config.join(name);
        let unit = |name| self.units.join(name);
        let mut all = vec![(SETTINGS, own("config.toml"))];
        if let Some(run_config) = &self.run_config {
            all.push(("strata_run_config", run_config.clone()));
            all.push(("strata_profile", own("strata-profile.json")));
        }
        all.push(("voxtype", own("voxtype.toml")));
        all.push(("voice_unit", unit("jarvis.service")));
        if self.run_config.is_some() {
            all.push(("strata_unit", unit("jarvis-strata.service")));
        }
        all
    }

    /// Whether the user keeps a file shut, its links followed.
    fn is_shut(&self, path: &Path) -> bool {
        let own = [real(&self.config), real(&self.live_config)];
        let mut boundary = self.boundary.clone();
        boundary.protected.retain(|folder| !own.contains(folder));
        let in_the_first = |sandbox: &PathBuf| {
            path.starts_with(real(&self.live_config)) && !path.starts_with(real(sandbox))
        };
        boundary.is_secret(path) || self.sandbox_config.as_ref().is_some_and(in_the_first)
    }

    /// The names of the files that may be read: those that are set up and not shut.
    pub fn readable(&self) -> Vec<&'static str> {
        let open = |(name, path): (&'static str, PathBuf)| {
            (is_set(&path) && !self.is_shut(&real(&path))).then_some(name)
        };
        self.all().into_iter().filter_map(open).collect()
    }

    /// One file, or one section of it, with what is secret left out; or why not, for the model.
    pub fn read(&self, name: &str, section: &str) -> Result<String, Unread> {
        let found = self.all().into_iter().find(|(known, _)| *known == name);
        let Some((_, path)) = found.filter(|(_, path)| is_set(path)) else {
            return Err(of_file("not_set_up", &[("name", name)]).into());
        };
        let shown = path.display().to_string();
        let resolved = real(&path);
        if self.is_shut(&resolved) {
            return Err(of_file("private", &[("path", &shown)]).into());
        }
        let data = content(&resolved)?;
        let text = String::from_utf8_lossy(&data[..data.len().min(TOLD.file_bytes)]);
        let mut text = if name == SETTINGS {
            hide::secrets(&hide::unknown(&text))
        } else {
            hide::secrets(&text)
        };
        let section = strip(section);
        if !section.is_empty() {
            text = section_of(&text, section).ok_or_else(|| {
                let bare = section.trim_matches(['[', ']']);
                let have = Some(names(&text).join(", ")).filter(|have| !have.is_empty());
                let have = have.as_deref().unwrap_or("none");
                let about = [("path", &*shown), ("section", bare), ("have", have)];
                Unread {
                    why: of_file("no_section", &about),
                    is_data: true,
                }
            })?;
        }
        let beside = shown.chars().count() + TOLD.beside_file;
        let room = self.letters.saturating_sub(beside);
        if let Some((end, _)) = text.char_indices().nth(room) {
            text.truncate(end);
            text += &of_file("cut", &[("room", &room.to_string())]);
        }
        Ok(of_file("file", &[("path", &shown), ("text", &text)]))
    }
}

/// An unset path is `.`, as Python writes it.
fn is_set(path: &Path) -> bool {
    !matches!(path.to_str(), Some("" | "."))
}

/// The start of a file at a path without links, or why it is not read. A folder or a file that became a
/// link since the path was judged is not followed.
fn content(path: &Path) -> Result<Vec<u8>, String> {
    let shown = path.display().to_string();
    let unread = |error: io::Error| {
        let why = reason(&error);
        of_file("unread", &[("path", &shown), ("why", &why)])
    };
    let file = opened(path).map_err(unread)?;
    if !file.metadata().map_err(unread)?.is_file() {
        return Err(of_file("no_file", &[("path", &shown)]));
    }
    let mut data = Vec::new();
    let most = TOLD.file_bytes as u64 + 1;
    file.take(most).read_to_end(&mut data).map_err(unread)?;
    Ok(data)
}

fn opened(path: &Path) -> io::Result<File> {
    let (Some(name), Some(folder)) = (path.file_name(), path.parent()) else {
        return Err(io::ErrorKind::IsADirectory.into());
    };
    let flags = OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC;
    Ok(openat(open_folder(folder)?, name, flags, Mode::empty())?.into())
}

/// One `[section]` of a file with its heading. The section's own tables, `[section.table]`, are part of it.
fn section_of(text: &str, section: &str) -> Option<String> {
    let wanted = strip(section).trim_matches(['[', ']']);
    let wanted = folded(strip(wanted));
    let headings: Vec<_> = headings(text).collect();
    let mut kept = Vec::new();
    for (at, (start, name)) in headings.iter().enumerate() {
        let name = folded(name);
        let below = name.strip_prefix(&wanted);
        if below.is_some_and(|below| below.is_empty() || below.starts_with('.')) {
            let end = headings.get(at + 1).map_or(text.len(), |(next, _)| *next);
            kept.push(text[*start..end].trim_matches('\n'));
        }
    }
    (!kept.is_empty()).then(|| kept.join("\n\n"))
}

/// Where each heading begins, and its name.
fn headings(text: &str) -> impl Iterator<Item = (usize, &str)> {
    let found = HEADING.captures_iter(text);
    found.filter_map(|found| Some((found.get(0)?.start(), strip(found.get(1)?.as_str()))))
}

/// The names of a file's sections, each once, in their order.
fn names(text: &str) -> Vec<&str> {
    let mut names = Vec::new();
    for (_, name) in headings(text) {
        let name = name.split('.').next().unwrap_or_default();
        if !names.contains(&name) {
            names.push(name);
        }
    }
    names
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::symlink};

    use super::*;

    fn files(home: &Path) -> Files {
        let config = home.join("config/jarvis-host");
        let units = home.join("config/systemd/user");
        fs::create_dir_all(&config).unwrap();
        fs::create_dir_all(&units).unwrap();
        Files {
            live_config: config.clone(),
            sandbox_config: None,
            units,
            run_config: Some(".".into()),
            boundary: Boundary {
                home: home.into(),
                protected: vec![config.clone(), home.join("state/jarvis-host")],
                ..Boundary::default()
            },
            config,
            letters: 3000,
        }
    }

    fn place() -> (tempfile::TempDir, Files) {
        let home = tempfile::tempdir().unwrap();
        let files = files(&real(home.path()));
        (home, files)
    }

    #[test]
    fn only_a_file_of_the_list_is_read() {
        let (_home, files) = place();
        fs::write(files.config.join("config.toml"), "[audio]\nvoice = \"x\"\n").unwrap();
        assert!(files.read("config", "").unwrap().contains("voice"));
        let named = [
            "config",
            "strata_profile",
            "voxtype",
            "voice_unit",
            "strata_unit",
        ];
        assert_eq!(files.readable(), named);
        for other in [
            "/etc/passwd",
            "../config.toml",
            "config.toml",
            "",
            "strata_run_config",
        ] {
            let said = files.read(other, "").unwrap_err();
            assert_eq!(said, format!("{other} is not set up").into());
        }
        let no_section = files.read("config", "none").unwrap_err();
        assert!(no_section.is_data && no_section.why.ends_with("(it has: audio)"));
    }

    #[test]
    fn a_link_leads_to_no_file_that_is_shut() {
        let (home, files) = place();
        let state = real(home.path()).join("state/jarvis-host");
        fs::create_dir_all(&state).unwrap();
        fs::write(state.join("strata.env"), "STRATA_API_KEY=hunter2\n").unwrap();
        let path = files.config.join("config.toml");
        symlink(state.join("strata.env"), &path).unwrap();
        assert!(
            files
                .read("config", "")
                .unwrap_err()
                .why
                .ends_with("is kept private")
        );
        assert!(!files.readable().contains(&"config"));

        // One to a file of the user's own is followed, for those who keep their settings elsewhere.
        fs::remove_file(&path).unwrap();
        fs::write(home.path().join("kept.toml"), "[audio]\n").unwrap();
        symlink(home.path().join("kept.toml"), &path).unwrap();
        assert!(files.read("config", "").unwrap().ends_with("[audio]\n"));
    }

    #[test]
    fn a_file_or_folder_that_became_a_link_since_it_was_judged_is_not_read() {
        let home = tempfile::tempdir().unwrap();
        let home = real(home.path());
        let [judged, other] = ["judged", "other"].map(|name| home.join(name));
        fs::create_dir_all(&other).unwrap();
        fs::write(other.join("config.toml"), "secret").unwrap();
        symlink(&other, &judged).unwrap();
        assert!(content(&judged.join("config.toml")).is_err());
        symlink(other.join("config.toml"), home.join("linked")).unwrap();
        assert!(content(&home.join("linked")).is_err());
        assert_eq!(content(&other.join("config.toml")).unwrap(), b"secret");
    }

    #[test]
    fn the_second_profile_reads_nothing_of_the_first() {
        let (_home, mut files) = place();
        let sandbox = files.live_config.join("sandbox");
        fs::create_dir(&sandbox).unwrap();
        fs::write(files.live_config.join("config.toml"), "[live]\n").unwrap();
        fs::write(sandbox.join("voxtype.toml"), "[own]\n").unwrap();
        symlink(
            files.live_config.join("config.toml"),
            sandbox.join("config.toml"),
        )
        .unwrap();
        files.config = sandbox.clone();
        files.sandbox_config = Some(sandbox);
        assert!(files.read("voxtype", "").is_ok());
        assert!(
            files
                .read("config", "")
                .unwrap_err()
                .why
                .ends_with("is kept private")
        );
    }

    #[test]
    fn a_section_has_its_tables_and_ends_at_the_next() {
        let text = "a = 1\n[Audio]\nx = 1\n\n [files] \ny = 2\n[audio.more]\nz = 3\n";
        let section = section_of(text, "[audio]").unwrap();
        assert_eq!(section, "[Audio]\nx = 1\n\n[audio.more]\nz = 3");
        assert_eq!(names(text), ["Audio", "files", "audio"]);
        assert_eq!(section_of(text, "aud"), None);
    }

    #[test]
    fn a_long_file_is_cut_by_letters() {
        let (_home, mut files) = place();
        files.letters = 400;
        fs::write(files.config.join("config.toml"), "#é\n".repeat(900)).unwrap();
        let said = files.read("config", "").unwrap();
        assert!(said.chars().count() <= 400, "{said}");
        assert!(said.contains("ask for one section"));
        files.letters = 1;
        assert!(
            files
                .read("config", "")
                .unwrap()
                .contains("[cut at 0 characters")
        );
    }
}
