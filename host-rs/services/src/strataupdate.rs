//! Keeps the local Strata current through its own update commands (ADR 0032).
//!
//! Strata's signed feed says whether its engine or its Control is behind. Strata installs what is
//! newer and test-starts the new engine with Jarvis's own limits. Then the versions it replaced go:
//! old engines through `strata components remove`, which never deletes the one in use, and old
//! folders of Control that nothing runs from. A version with somebody's model in it stays.

use std::{
    collections::BTreeSet,
    fmt, fs, io,
    path::{Path, PathBuf},
    time::Duration,
};

use serde_json::{Map, Value, json};

use crate::{
    contract::{UPDATES, of_updates},
    engine::{components, control_in_use, names, stranded_files, version_key},
    files::write_private,
    lifecycle::{Audit, Talk},
    memory,
    place::Place,
    python::{holds, lines, reason, text_of, trouble},
    runconfig::RunConfig,
    statefile::StateFile,
    strata::{Role, Strata},
    units::strata_program,
    ways::{Call, Ended, Ways},
};

/// Its options, as the profile Jarvis serves has them.
const LEARNED: &str = "--expert-profile-save";
/// The results in the audit log of an update that waits for the next one: for free memory, or for a
/// model server that was off.
pub const WAITING: &str = "waiting";
pub const SERVER_OFF: &str = "server off";

/// Why Strata was not updated.
#[derive(Debug, PartialEq, Eq)]
pub enum NotUpdated {
    /// Strata, or something it needs, failed. It then keeps what it had.
    Failed(String),
    /// The model of the test start does not fit in the memory that is free now.
    NoRoom(String),
}

impl fmt::Display for NotUpdated {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (Self::Failed(why) | Self::NoRoom(why)) = self;
        to.write_str(why)
    }
}

impl std::error::Error for NotUpdated {}

impl From<io::Error> for NotUpdated {
    fn from(why: io::Error) -> Self {
        Self::Failed(reason(&why))
    }
}

/// What is installed, and what the feed offers that is newer. Empty when nothing is.
#[derive(Debug, PartialEq, Eq)]
pub struct Versions {
    engine: String,
    engine_offered: String,
    control: String,
    control_offered: String,
}

impl Versions {
    /// Reads the answer of `strata update --check --json`.
    fn of(data: &Map<String, Value>) -> Self {
        let (engine, control) = (section(data, "engine"), section(data, "control"));
        let status = |part: &Map<String, Value>, wanted: &[&str]| {
            let status = part.get("status").and_then(Value::as_str);
            status.is_some_and(|status| wanted.contains(&status))
        };
        let newer = |yes: bool, version: String| if yes { version } else { String::new() };
        Self {
            engine: text(section(&engine, "installed").get("version")),
            engine_offered: newer(
                status(&engine, &["available", "install"]),
                text(section(&engine, "offered").get("version")),
            ),
            control: text(control.get("installed")),
            control_offered: newer(
                status(&control, &["available"]),
                text(control.get("offered")),
            ),
        }
    }

    pub fn behind(&self) -> bool {
        !self.engine_offered.is_empty() || !self.control_offered.is_empty()
    }
}

impl fmt::Display for Versions {
    fn fmt(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        let part = |name: &str, have: &str, offered: &str| {
            let have = match have {
                "" => of_updates("not_installed", &[]),
                have => have.to_owned(),
            };
            match offered {
                "" => format!("{name} {have}"),
                offered => format!("{name} {have} → {offered}"),
            }
        };
        let engine = part("engine", &self.engine, &self.engine_offered);
        let control = part("Control", &self.control, &self.control_offered);
        write!(to, "{engine}, {control}")
    }
}

/// What `strata update` changed.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Updated {
    /// The new version of each, or nothing.
    pub engine: String,
    pub control: String,
    /// The engines it installed without a full test start.
    pub unproven: BTreeSet<String>,
}

impl Updated {
    pub fn changed(&self) -> bool {
        !self.engine.is_empty() || !self.control.is_empty()
    }

    /// Reads the answer of `strata update --yes --json`.
    fn of(data: &Map<String, Value>) -> Self {
        let mut updated = Self::default();
        for result in objects(data.get("results")) {
            if result.get("status").and_then(Value::as_str) != Some("updated") {
                continue;
            }
            let after = section(result, "installed_after");
            let some = |version: String| match version.is_empty() {
                true => of_updates("new_version", &[]),
                false => version,
            };
            let version = text(after.get("version"));
            match result.get("component").and_then(Value::as_str) {
                Some("engine") => {
                    updated.engine = some(version);
                    let test = section(result, "test_start");
                    let folder = text(after.get("folder"));
                    // Strata's own proof that the engine works: it loaded the model and answered.
                    // Without it Strata keeps the engine before, to fall back to.
                    if text(test.get("mode")) != "full" && !folder.is_empty() {
                        updated.unproven.insert(folder);
                    }
                }
                Some("control") => {
                    updated.control = some(match version.is_empty() {
                        true => text(result.get("installed_after")),
                        false => version,
                    });
                }
                _ => {}
            }
        }
        updated
    }
}

/// Says for `jarvisctl doctor` whether Strata is current, by what a check found. `last` is what the
/// audit log has as the result of the last update, and `is_off` whether the model server is off now:
/// the next update waits for it.
pub fn note(found: Result<Versions, NotUpdated>, last: &str, is_off: bool) -> String {
    let versions = match found {
        Err(why) => return of_updates("strata_unread", &[("why", &why.to_string())]),
        Ok(versions) => versions,
    };
    let name = if versions.behind() {
        "strata_behind"
    } else {
        "strata_current"
    };
    let waited = match last {
        _ if is_off => of_updates("strata_server_off", &[]),
        WAITING => of_updates("strata_waited", &[]),
        _ => String::new(),
    };
    let about = [("versions", &*versions.to_string()), ("waited", &waited)];
    of_updates(name, &about)
}

/// The Strata on this computer, and how it is asked.
pub struct Installed<'a> {
    strata: &'a Strata,
    place: &'a Place,
    ways: &'a mut dyn Ways,
}

impl<'a> Installed<'a> {
    /// `None` when Strata runs on another computer, or is not installed here.
    pub fn here(strata: &'a Strata, place: &'a Place, ways: &'a mut dyn Ways) -> Option<Self> {
        let active = format!("{}/control/active.json", components(strata));
        let here = strata.mode != Role::Remote && Path::new(&active).is_file();
        here.then_some(Self {
            strata,
            place,
            ways,
        })
    }

    /// Runs one `strata` command, without a sound.
    fn ask(&mut self, args: &[&str], seconds: u64) -> Result<Ended, NotUpdated> {
        let program = strata_program(self.strata, self.place);
        let args: Vec<_> = std::iter::once(program.as_str())
            .chain(args.iter().copied())
            .map(str::to_owned)
            .collect();
        let home = Path::new(&self.strata.home);
        let within = match home.is_dir() {
            true => home,
            false => &self.place.folders.home,
        };
        let call = Call {
            with: &[
                ("STRATA_DATA_DIR", &self.strata.home),
                ("XDG_DATA_HOME", &self.strata.components_parent),
                ("PIPEWIRE_REMOTE", "/nonexistent"),
                ("PULSE_SERVER", "unix:/nonexistent"),
            ],
            ..Call::of(&args, within, Duration::from_secs(seconds))
        };
        self.ways.run(&call).map_err(NotUpdated::Failed)
    }

    /// Asks the feed what is newer. Nothing but the feed is downloaded.
    ///
    /// # Errors
    ///
    /// Strata could not read its feed, or gave no answer.
    pub fn check(&mut self) -> Result<Versions, NotUpdated> {
        let done = self.ask(&["update", "--check", "--json"], UPDATES.strata.check_s)?;
        Ok(Versions::of(&answer(&done, "update --check")?))
    }

    /// Refuses while the model of the test start would not fit beside what runs (ADR 0029).
    ///
    /// The test start loads the model outside the unit's own memory check. What the running server
    /// holds counts as free, since it is stopped first. The refusal goes to the audit log as from
    /// `action`.
    ///
    /// # Errors
    ///
    /// The model does not fit, and `strata.allow_low_ram` is off.
    pub fn require_room(&self, action: &str, audit: Audit<'_>) -> Result<(), NotUpdated> {
        let verdict = match test_data(self.place) {
            None => memory::check(self.strata, self.place),
            Some((data, args)) => {
                let resident = args.iter().any(|arg| arg == "--resident-experts");
                let path = self.place.profile_file();
                let model = RunConfig { path, data, args }.model();
                memory::of_model(model, resident, self.strata, self.place)
            }
        };
        if !verdict.short() {
            return Ok(());
        }
        audit("ram_refused", verdict.event(action));
        Err(NotUpdated::NoRoom(verdict.why()))
    }

    /// Installs the newer engine and Control. Strata test-starts the engine before it switches.
    ///
    /// # Errors
    ///
    /// Strata refused or failed.
    pub fn update(&mut self) -> Result<Updated, NotUpdated> {
        let test = format!("{}/strata-update-test.json", self.place.state);
        let mut args = vec!["update", "--yes", "--json"];
        let data = test_data(self.place);
        if let Some((data, _)) = &data {
            write_private(&test, &json!(data).to_string())?;
            args.extend(["--model-config", &test]);
        }
        let done = self.ask(&args, UPDATES.strata.update_s);
        if data.is_some() {
            let _ = fs::remove_file(&test);
        }
        let updated = Updated::of(&answer(&done?, "update")?);
        // The next update must still keep what this one can fall back to.
        let mut unproven = unproven(self.place);
        unproven.extend(updated.unproven.iter().cloned());
        remember(self.place, &unproven)?;
        Ok(updated)
    }

    fn engines(&mut self) -> Result<Vec<Map<String, Value>>, NotUpdated> {
        let done = self.ask(
            &["components", "engines", "--json"],
            UPDATES.strata.remove_s,
        )?;
        let data = answer(&done, "components engines")?;
        let families = objects(data.get("families"));
        let engines = families.flat_map(|family| objects(family.get("engines")));
        Ok(engines.cloned().collect())
    }

    /// Removes the engines and the versions of Control that are not in use, and returns what went.
    ///
    /// Strata refuses to remove the engine in use, one that runs and one that was chosen. An engine
    /// without a full test start stays, and so does the one before it, which Strata falls back to
    /// when the new one fails its first start. `new` has those this update installed. Earlier ones
    /// are remembered until they have run. A version stays, too, when a run config of either mode
    /// names a file in it that the version in use lacks, and when somebody's model is in it.
    ///
    /// # Errors
    ///
    /// Strata could not list its engines, or a folder could not be deleted.
    pub fn remove_old(
        &mut self,
        new: &BTreeSet<String>,
        talk: &mut dyn Talk,
    ) -> Result<Vec<String>, NotUpdated> {
        let mut removed = Vec::new();
        let engines = self.engines()?;
        let folder_of = |engine: &Map<String, Value>| text(engine.get("folder"));
        let is = |engine: &Map<String, Value>, what: &str| engine.get(what).is_some_and(holds);
        let waits = |folder: &String| {
            let mut same = engines.iter().filter(|engine| folder_of(engine) == *folder);
            let ran = same.clone().any(|engine| is(engine, "running"));
            same.next().is_some() && !ran
        };
        let earlier = unproven(self.place).into_iter().filter(waits);
        let unproven: BTreeSet<_> = new.iter().cloned().chain(earlier).collect();
        remember(self.place, &unproven)?;
        let families = engines
            .iter()
            .filter(|engine| unproven.contains(&folder_of(engine)));
        let cautious: BTreeSet<_> = families.map(|engine| text(engine.get("family"))).collect();
        let root = components(self.strata);
        for engine in &engines {
            let (folder, family) = (folder_of(engine), text(engine.get("family")));
            let stays = ["newest", "active", "running", "pinned"];
            if folder.is_empty()
                || !is(engine, "can_delete")
                || stays.into_iter().any(|what| is(engine, what))
                || cautious.contains(&family)
            {
                continue;
            }
            // An engine made for one kind of model is in a folder of that kind.
            let at = match text(engine.get("path")) {
                path if path.is_empty() => format!("{root}/engine/{folder}"),
                path => path,
            };
            if self.needed(&at, None, talk) {
                continue;
            }
            let mut args = vec!["components", "remove", &folder];
            // Two families may have a folder of this name, and Strata takes the name of only some.
            if !family.contains(':') {
                args.extend(["--family", &family]);
            }
            args.push("--json");
            let done = self.ask(&args, UPDATES.strata.remove_s)?;
            match answer(&done, &format!("components remove {folder}")) {
                Ok(_) => removed.push(format!("engine {folder}")),
                Err(why) => talk.warn(&why.to_string()),
            }
        }
        let Some(current) = control_in_use(self.strata) else {
            return Ok(removed);
        };
        let root = format!("{root}/control");
        for name in old_controls(&root, &current) {
            let folder = format!("{root}/{name}");
            let current = PathBuf::from(format!("{root}/{current}"));
            if !self.needed(&folder, Some(&current), talk) {
                fs::remove_dir_all(&folder)
                    .map_err(|why| NotUpdated::Failed(trouble(&why, &folder)))?;
                removed.push(format!("Control {name}"));
            }
        }
        Ok(removed)
    }

    /// Whether an old version has to stay, and says why.
    fn needed(&self, folder: &str, current: Option<&Path>, talk: &mut dyn Talk) -> bool {
        let stranded = stranded_files(self.strata, folder);
        let why = match (stranded.first(), model_in(Path::new(folder), current)) {
            (Some(path), _) => of_updates("still_named", &[("path", path)]),
            (None, Ok(None)) => return false,
            (None, Ok(Some(model))) => {
                of_updates("holds_model", &[("path", &model.to_string_lossy())])
            }
            (None, Err(why)) => of_updates("not_read", &[("why", &reason(&why))]),
        };
        let path = Path::new(folder);
        let name = |path: Option<&Path>| {
            let name = path.and_then(Path::file_name).unwrap_or_default();
            name.to_string_lossy().into_owned()
        };
        let what = format!("{} {}", name(path.parent()), name(Some(path)));
        talk.warn(&of_updates("kept", &[("what", &what), ("why", &why)]));
        true
    }
}

fn text(value: Option<&Value>) -> String {
    let text = value.and_then(Value::as_str);
    text.unwrap_or_default().to_owned()
}

fn section(data: &Map<String, Value>, key: &str) -> Map<String, Value> {
    let section = data.get(key).and_then(Value::as_object);
    section.cloned().unwrap_or_default()
}

fn objects(value: Option<&Value>) -> impl Iterator<Item = &Map<String, Value>> {
    let all = value.and_then(Value::as_array).into_iter().flatten();
    all.filter_map(Value::as_object)
}

/// The JSON object a command with `--json` printed last.
fn answer(done: &Ended, what: &str) -> Result<Map<String, Value>, NotUpdated> {
    let code = || of_updates("exit", &[("code", &done.code.to_string())]);
    let last = lines(done.out.trim()).last().copied().unwrap_or_default();
    let Ok(data) = serde_json::from_str::<Map<String, Value>>(last) else {
        let last = lines(done.err.trim()).last().map(|line| (*line).to_owned());
        let about = [("what", what), ("why", &last.unwrap_or_else(code))];
        return Err(NotUpdated::Failed(of_updates("strata_silent", &about)));
    };
    if done.code == 0 && data.get("ok") != Some(&Value::Bool(false)) {
        return Ok(data);
    }
    let said = ["error", "message"].into_iter();
    let mut said = said.filter_map(|key| data.get(key).filter(|value| holds(value)));
    let why = said.next().map_or_else(code, text_of);
    let about = [("what", what), ("why", &why)];
    Err(NotUpdated::Failed(of_updates("strata_failed", &about)))
}

/// The run config that Strata test-starts a new engine with, and the engine's options in it: the
/// profile Jarvis serves.
///
/// It has Jarvis's own limits, above all the video memory left for games, so the test start does
/// not take what a running game holds. It does not learn which experts are used: one token is no
/// use for that. `None` when Jarvis has written no profile yet.
fn test_data(place: &Place) -> Option<(Map<String, Value>, Vec<String>)> {
    let profile = fs::read_to_string(place.profile_file()).ok()?;
    let mut data: Map<String, Value> = serde_json::from_str(&profile).ok()?;
    let args = data.get("args").and_then(Value::as_array);
    let mut args: Vec<_> = args.into_iter().flatten().map(text_of).collect();
    if let Some(at) = args.iter().position(|arg| arg == LEARNED) {
        args.drain(at..args.len().min(at + 2));
    }
    let log = format!("{}/strata-update-test.log", place.state);
    data.insert("args".into(), json!(args));
    data.insert("args_written".into(), json!(args));
    data.insert("log".into(), log.into());
    Some((data, args))
}

fn unproven_file(place: &Place) -> StateFile {
    StateFile {
        path: format!("{}/strata-unproven.json", place.state),
        version: 1,
    }
}

/// The engines that were installed without a full test start and have not run since.
fn unproven(place: &Place) -> BTreeSet<String> {
    let state = unproven_file(place).read().unwrap_or_default();
    let names = state.get("engines").and_then(Value::as_array);
    let names = names.into_iter().flatten().filter_map(Value::as_str);
    let names = names.filter(|name| !name.is_empty());
    names.map(str::to_owned).collect()
}

fn remember(place: &Place, engines: &BTreeSet<String>) -> io::Result<()> {
    if engines.is_empty() {
        return unproven_file(place).remove();
    }
    let mut state = Map::new();
    state.insert("engines".into(), json!(engines));
    unproven_file(place).write(state)
}

/// The versions of Control in `root` other than the one in use that no program runs from.
fn old_controls(root: &str, current: &str) -> Vec<String> {
    let old = |name: &String| {
        let folder = PathBuf::from(format!("{root}/{name}"));
        name != current
            && name.starts_with(|first: char| first.is_ascii_digit())
            && fs::symlink_metadata(&folder).is_ok_and(|found| found.is_dir())
            && !runs_from(&folder)
    };
    let mut old: Vec<_> = names(root).filter(old).collect();
    old.sort_by_key(|name| version_key(name));
    old
}

/// Whether a running program was started from `folder` or works in it.
fn runs_from(folder: &Path) -> bool {
    let programs = fs::read_dir("/proc").into_iter().flatten().flatten();
    let mut programs = programs.filter(|entry| {
        let name = entry.file_name();
        name.as_encoded_bytes().iter().all(u8::is_ascii_digit)
    });
    programs.any(|program| {
        ["exe", "cwd"].into_iter().any(|link| {
            let to = fs::read_link(program.path().join(link));
            to.is_ok_and(|to| to.starts_with(folder))
        })
    })
}

/// A model in `folder` that did not come with Strata, by its path in there.
///
/// Control comes with a few small ones, which are in `current` too, the version in use. An error
/// says that a part of the folder cannot be read.
fn model_in(folder: &Path, current: Option<&Path>) -> io::Result<Option<PathBuf>> {
    if !folder.is_dir() {
        return Ok(None);
    }
    let mut rest = vec![PathBuf::new()];
    while let Some(at) = rest.pop() {
        let (mut files, mut folders) = (Vec::new(), Vec::new());
        for entry in fs::read_dir(folder.join(&at))? {
            let entry = entry?;
            let kind = match entry.file_type()?.is_dir() {
                true => &mut folders,
                false => &mut files,
            };
            kind.push(at.join(entry.file_name()));
        }
        files.sort();
        let somebodys = |file: &PathBuf| {
            let ending = file.extension().unwrap_or_default().to_string_lossy();
            let ending = ending.to_lowercase();
            UPDATES.strata.models.contains(&ending)
                && !current.is_some_and(|current| current.join(file).is_file())
        };
        if let Some(model) = files.into_iter().find(somebodys) {
            return Ok(Some(model));
        }
        folders.sort();
        rest.extend(folders.into_iter().rev());
    }
    Ok(None)
}
