//! The files under `artifacts/<category>/`. No link is followed on the way, nor read or replaced.

use std::{
    ffi::OsStr,
    fs::{self, File},
    io::{self, Read as _},
    os::{fd::OwnedFd, unix::ffi::OsStrExt as _},
    path::PathBuf,
};

use jarvis_contracts::{
    TEXTS,
    artifacts::{CATEGORIES, LARGEST, is_path, kind as shown_as},
};
use jarvis_system::{
    file::{Refusal, is_swapped, open_folder, open_regular_in},
    scope::Stop,
    target::{No, State, Target, enter, itself, kind},
    until::Until,
};
use rustix::{
    fs::{Dir, FileType, Mode, Stat},
    io::Errno,
};
use serde_json::{Value, json};

use crate::{
    changes::{Asked, new_path, stamp, words},
    content,
    failed::{Failed, say},
};

const MOST_LISTED: usize = 200;
const PRIVATE: Mode = Mode::from_raw_mode(0o600);

pub struct Files<'a> {
    pub workspace: PathBuf,
    /// Nothing is changed after this time, nor once the call was stopped.
    pub until: Until,
    pub stop: &'a Stop,
}

/// What is at the name of a category's folder.
enum Place {
    Open(OwnedFd),
    Missing,
    /// A link, and the sentence for whoever wants to go through it.
    Link(&'static str),
}

/// A place for a file: the folder of its category, and its name there.
struct Spot<'a> {
    path: &'a str,
    folder: OwnedFd,
    name: &'a str,
}

fn no(what: &str, path: &str) -> Failed {
    Failed::new(say(what, &[("path", path)]))
}

fn split(path: &str) -> Result<(&str, &str), Failed> {
    let parts = path.strip_prefix("artifacts/");
    match parts.and_then(|rest| rest.split_once('/')) {
        Some(parts) if is_path(path) => Ok(parts),
        _ => Err(Failed::new(
            TEXTS.at("artifacts").at("path_shape").words().to_owned(),
        )),
    }
}

/// Written as `12,345`.
fn size(bytes: u64) -> String {
    let digits = bytes.to_string();
    let mut said = String::new();
    for (at, digit) in digits.chars().enumerate() {
        if at > 0 && (digits.len() - at).is_multiple_of(3) {
            said.push(',');
        }
        said.push(digit);
    }
    said
}

fn told(no: No, path: &str) -> Failed {
    match no {
        No::Changed => Failed::new(say("changed", &[])),
        No::Linked => self::no("linked", path),
        No::Late => self::no("late", path),
        No::System(error) => error.into(),
    }
}

impl Files<'_> {
    pub fn create(&self, args: &Asked) -> Result<Value, Failed> {
        let content = content(args)?;
        let path = new_path(args);
        let (category, name) = split(&path)?;
        let Some(folder) = self.folder(category, &path, true)? else {
            return Err(Errno::NOENT.into());
        };
        let spot = Spot {
            path: &path,
            folder,
            name,
        };
        let overwrite = args.get("overwrite") == Some(&Value::Bool(true));
        let found = spot.found()?;
        match found.as_ref().map(kind) {
            Some(FileType::Symlink) => return Err(no("link", &path)),
            Some(_) if !overwrite => return Err(no("exists", &path)),
            Some(FileType::Directory) => return Err(no("folder", &path)),
            _ => {}
        }
        let old = found.as_ref().map(State::from);
        self.write(spot, old, content)?;
        Ok(said("saved", &path, content))
    }

    pub fn update(&self, args: &Asked) -> Result<Value, Failed> {
        let content = content(args)?;
        let path = words(args, "path");
        let (spot, found) = self.spot(path, "missing")?;
        let old = match args.get("built") {
            None => found,
            Some(built) => {
                let (text, state) = spot.read()?;
                if *built != stamp(&text) {
                    return Err(Failed::new(say("changed", &[])));
                }
                state
            }
        };
        self.write(spot, Some(old), content)?;
        Ok(said("updated", path, content))
    }

    pub fn delete(&self, path: &str) -> Result<Value, Failed> {
        let (spot, old) = self.spot(path, "gone")?;
        self.going(path)?;
        let target = self.target(spot, Some(old), false);
        target.delete().map_err(|why| told(why, path))?;
        Ok(json!({"text": say("deleted", &[("path", path)])}))
    }

    fn write(&self, spot: Spot<'_>, old: Option<State>, content: &str) -> Result<(), Failed> {
        let path = spot.path;
        let still = || match self.stop.is_set() {
            true => Err(io::ErrorKind::Interrupted.into()),
            false => Ok(()),
        };
        let done = self
            .target(spot, old, true)
            .replace(content.as_bytes(), still);
        done.map_err(|why| self.going(path).err().unwrap_or_else(|| told(why, path)))
    }

    fn target<'a>(&self, spot: Spot<'a>, old: Option<State>, single: bool) -> Target<'a> {
        Target {
            folder: spot.folder,
            name: OsStr::new(spot.name),
            single,
            old,
            rights: PRIVATE,
            until: self.until,
        }
    }

    /// Whether something may still be changed.
    fn going(&self, path: &str) -> Result<(), Failed> {
        if self.stop.is_set() || self.until.is_over() {
            return Err(no("late", path));
        }
        Ok(())
    }

    pub fn read(&self, path: &str) -> Result<String, Failed> {
        Ok(self.spot(path, "missing")?.0.read()?.0)
    }

    /// The artifacts of each category, or of one, by their names.
    pub fn listed(&self, category: &str) -> Result<Value, Failed> {
        let mut rows = Vec::new();
        for one in CATEGORIES {
            if !category.is_empty() && one != category {
                continue;
            }
            let mut names = self.names(one)?;
            names.sort_by_key(|name| (name.to_lowercase(), name.clone()));
            for name in names {
                if rows.len() == MOST_LISTED {
                    break;
                }
                let path = format!("artifacts/{one}/{name}");
                if !is_path(&path) {
                    continue;
                }
                let Some((spot, found)) = self.found(&path)? else {
                    continue;
                };
                // A report is HTML to the model, as it can change it. Any other HTML is code.
                let is_ours = || {
                    spot.read()
                        .is_ok_and(|(page, _)| jarvis_reports::read(&page).is_ok())
                };
                let kind = match shown_as(&path) {
                    "html" if !is_ours() => "code",
                    kind => kind,
                };
                let bytes = size(u64::try_from(found.size).unwrap_or_default());
                rows.push(say(
                    "row",
                    &[("path", &path), ("kind", kind), ("size", &bytes)],
                ));
            }
        }
        let text = match (rows.is_empty(), category) {
            (false, _) => rows.join("\n"),
            (true, "") => say("none", &[]),
            (true, category) => say("none_in", &[("category", category)]),
        };
        Ok(json!({"text": text, "of_files": !rows.is_empty()}))
    }

    fn names(&self, category: &str) -> Result<Vec<String>, Failed> {
        let Place::Open(folder) = self.place(category, "", false)? else {
            return Ok(Vec::new());
        };
        let mut names = Vec::new();
        for entry in Dir::new(folder)? {
            let entry = entry?;
            let name = OsStr::from_bytes(entry.file_name().to_bytes());
            names.extend(name.to_str().map(str::to_owned));
        }
        Ok(names)
    }

    /// The place of a file that is there, and which file it is. `none` is what to say when it is not.
    fn spot<'a>(&self, path: &'a str, none: &str) -> Result<(Spot<'a>, State), Failed> {
        self.found(path)?.ok_or_else(|| no(none, path))
    }

    fn found<'a>(&self, path: &'a str) -> Result<Option<(Spot<'a>, State)>, Failed> {
        let (category, name) = split(path)?;
        let Some(folder) = self.folder(category, "", false)? else {
            return Ok(None);
        };
        let spot = Spot { path, folder, name };
        Ok(match spot.found()? {
            Some(found) if kind(&found) == FileType::RegularFile => {
                Some((spot, State::from(&found)))
            }
            _ => None,
        })
    }

    /// Opens the folder of a category, none when it is missing.
    fn folder(&self, category: &str, path: &str, make: bool) -> Result<Option<OwnedFd>, Failed> {
        match self.place(category, path, make)? {
            Place::Open(folder) => Ok(Some(folder)),
            Place::Missing => Ok(None),
            Place::Link(what) => Err(Failed::new(say(what, &[]))),
        }
    }

    /// Looks for the folder of a category. With `make` what is missing is made, for the file at `path`.
    fn place(&self, category: &str, path: &str, make: bool) -> Result<Place, Failed> {
        if make {
            self.going(path)?;
            fs::create_dir_all(&self.workspace)?;
        }
        let mut folder = match open_folder(&self.workspace) {
            Err(Errno::NOENT) => return Ok(Place::Missing),
            Err(error) if is_swapped(error) => return Ok(Place::Link("root_link")),
            folder => folder?,
        };
        for name in ["artifacts", category] {
            let name = OsStr::new(name);
            folder = match enter(&folder, name, make.then_some(self.until)) {
                Ok(inside) => inside,
                Err(No::System(error)) => match Errno::from_io_error(&error) {
                    Some(Errno::NOENT) if !make => return Ok(Place::Missing),
                    Some(errno) if is_swapped(errno) => {
                        return match kind(&itself(&folder, name)?) {
                            FileType::Symlink => Ok(Place::Link("folder_link")),
                            _ if make => Err(Errno::EXIST.into()),
                            _ => Ok(Place::Missing),
                        };
                    }
                    _ => return Err(error.into()),
                },
                Err(why) => return Err(told(why, path)),
            };
        }
        Ok(Place::Open(folder))
    }
}

impl Spot<'_> {
    /// What has the name, even if that is a link.
    fn found(&self) -> Result<Option<Stat>, Failed> {
        match itself(&self.folder, OsStr::new(self.name)) {
            Err(Errno::NOENT) => Ok(None),
            found => Ok(Some(found?)),
        }
    }

    /// The text, and which file it was read from.
    fn read(&self) -> Result<(String, State), Failed> {
        let file = open_regular_in(&self.folder, OsStr::new(self.name), true);
        let file = file.map_err(|why| match why {
            Refusal::Linked => no("linked", self.path),
            Refusal::Unopened => no("unopened", self.path),
            _ => no("missing", self.path),
        })?;
        let state = State::from(&file.metadata()?);
        let text = text(file, self.path)?;
        Ok((text, state))
    }
}

fn text(file: File, path: &str) -> Result<String, Failed> {
    let mut read = Vec::new();
    file.take(LARGEST as u64 + 1).read_to_end(&mut read)?;
    if read.len() > LARGEST {
        return Err(no("large", path));
    }
    String::from_utf8(read).map_err(|_| no("not_text", path))
}

fn said(what: &str, path: &str, content: &str) -> Value {
    let size = size(content.len() as u64);
    json!({"text": say(what, &[("path", path), ("size", &size)])})
}
