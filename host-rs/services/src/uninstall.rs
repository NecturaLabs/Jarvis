//! `jarvisctl uninstall`: stops and removes what Jarvis installed (ADR 0019).
//!
//! What goes is what the install record lists. An install from before the record goes by the names
//! Jarvis installs under. Nothing here deletes the settings, a model, a voice or the user's data,
//! whatever is asked: the last lines say where they are. The checkout, the workspace and Strata are
//! not touched either.

use std::{
    fs, io,
    path::{Path, PathBuf},
};

use jarvis_settings::{folders::real, words::quoted};
use serde_json::{Map, Value, json};

use crate::{
    Refused,
    contract::said,
    lifecycle::Talk,
    place::Place,
    python::trouble,
    record::{self, Record},
    setup::{TIMER, UPDATE},
    strata::{Mode, Strata, set},
    systemd::Systemd,
    units::{JARVIS, SPEECH, STRATA},
    workspace,
};

/// In the order they stop: the timer before the update it starts, the voice before its model.
const UNITS: [&str; 5] = [TIMER, UPDATE, JARVIS, SPEECH, STRATA];
/// The folders and files `uv` and packages make at the top of an environment. Others are somebody's
/// own.
const VENV_FOLDERS: [&str; 6] = ["bin", "lib", "lib64", "include", "share", "etc"];
const VENV_FILES: [&str; 6] = [
    "pyvenv.cfg",
    ".gitignore",
    ".lock",
    "CACHEDIR.TAG",
    "CMakeLists.txt",
    "COPYING",
];
/// What the user types to go on.
const CONFIRM: &str = "yes";

/// The options of the command.
#[derive(Clone, Copy, Debug, Default)]
pub struct Asked {
    /// Goes on without a question.
    pub yes: bool,
    /// Options of earlier releases that deleted the user's own. They are refused.
    pub remove_config: bool,
    pub remove_data: bool,
    pub remove_models: bool,
}

/// What an uninstall stops, removes and keeps, and why.
#[derive(Debug, Default)]
struct Plan {
    recorded: bool,
    units: Vec<&'static str>,
    remove: Vec<(PathBuf, String)>,
    keep: Vec<(PathBuf, String)>,
    notes: Vec<String>,
    /// What only the user deletes, for the last lines.
    left: Vec<(String, PathBuf)>,
}

/// Something that could not be stopped or removed.
struct Failure {
    what: String,
    why: String,
}

/// Uninstalls Jarvis.
pub struct Uninstall<'a> {
    pub place: &'a Place,
    pub talk: &'a mut dyn Talk,
    /// Asks the user the question and returns what is typed. `None` where nobody can be asked.
    pub ask: Option<&'a mut dyn FnMut(&str) -> String>,
}

impl Uninstall<'_> {
    /// Removes what Jarvis installed, once the user agreed. Returns the exit code and what the
    /// command tells an agent, which is nothing when an option of an earlier release is given.
    pub fn run(&mut self, asked: Asked) -> (i32, Option<Value>) {
        let old = [
            (asked.remove_config, "--remove-config"),
            (asked.remove_data, "--remove-data"),
            (asked.remove_models, "--remove-models"),
        ];
        let old: Vec<_> = old
            .iter()
            .filter(|(given, _)| *given)
            .map(|(_, name)| *name)
            .collect();
        if !old.is_empty() {
            let about = [("options", old.join(" or "))];
            self.talk.warn(&said("gone_old_option", &about));
            return (2, None);
        }
        let plan = self.plan();
        self.show(&plan);
        let entry = |key: &'static str| move |(path, about): &(PathBuf, String)| json!({"path": path.to_string_lossy(), key: about});
        let mut answer = json!({
            "recorded": plan.recorded,
            "units": plan.units,
            "remove": plan.remove.iter().map(entry("what")).collect::<Vec<_>>(),
            "keep": plan.keep.iter().map(entry("why")).collect::<Vec<_>>(),
            "notes": plan.notes,
            "done": false,
            "stopped": [],
            "removed": [],
            "failed": [],
        });
        if plan.units.is_empty() && plan.remove.is_empty() {
            self.talk.line(&said("gone_nothing", &[]));
            self.say_left(&plan);
            answer["done"] = true.into();
            return (0, Some(answer));
        }
        if !asked.yes
            && let Some(code) = self.refused()
        {
            return (code, Some(answer));
        }
        let failed = self.remove(&plan, &mut answer);
        for one in &failed {
            let what = format!("could not remove {}", one.what);
            self.talk.check(&what, Some(&one.why));
        }
        answer["done"] = failed.is_empty().into();
        let failures = failed
            .iter()
            .map(|one| json!({"what": one.what, "why": one.why}));
        answer["failed"] = failures.collect();
        if !failed.is_empty() {
            return (1, Some(answer));
        }
        self.talk.line("Jarvis is uninstalled.");
        self.say_left(&plan);
        (0, Some(answer))
    }

    /// Says where the settings, the data and the models are.
    fn say_left(&mut self, plan: &Plan) {
        if !plan.left.is_empty() {
            self.talk.line(&said("gone_left", &[]));
        }
        for (what, path) in &plan.left {
            self.talk.line(&format!("  {}  ({what})", path.display()));
        }
    }

    fn plan(&self) -> Plan {
        let place = self.place;
        let mut plan = Plan::default();
        let record = record::read(place).unwrap_or_else(|Refused(why)| {
            plan.notes.push(said("gone_no_record", &[("why", why)]));
            None
        });
        let record = record.as_ref();
        plan.recorded = record.is_some();
        let settings = match place.settings() {
            Ok(settings) => Some(settings.values),
            Err(Refused(why)) => {
                plan.notes.push(said("gone_no_settings", &[("why", why)]));
                None
            }
        };
        let settings = settings.as_ref();
        plan.units = self.units(record, &mut plan.notes);
        for unit in &plan.units {
            let path = PathBuf::from(format!("{}/{unit}", place.unit_folder()));
            if is_there(&path) {
                plan.remove.push((path, format!("unit {unit}")));
            }
        }
        let venv = self.venv(record, &mut plan.notes);
        if let Some(own) = self.runs_from()
            && venv.as_ref() != Some(&own)
        {
            let about = [("path", own.display().to_string())];
            plan.notes.push(said("gone_runs_from", &about));
        }
        if let Some(link) = self.link(record, &mut plan.notes) {
            plan.remove
                .push((link, "the jarvisctl command link".into()));
        }
        plan.left = self.of_the_user(settings);
        let kept = plan.left.iter();
        plan.keep = kept
            .map(|(what, path)| (path.clone(), what.clone()))
            .collect();
        if let Some(settings) = settings {
            let folder = PathBuf::from(workspace::folder(settings, &place.folders.home));
            if folder.is_dir() {
                plan.keep.push((folder, said("keeps_workspace", &[])));
            }
        }
        let mut checkouts: Vec<PathBuf> = Vec::new();
        for checkout in venv.iter().filter_map(|venv| venv.parent()) {
            checkouts.push(checkout.to_owned());
        }
        if !checkouts.contains(&self.checkout()) {
            checkouts.push(self.checkout());
        }
        for checkout in checkouts {
            if checkout.join(".git").exists() {
                plan.keep.push((checkout, said("keeps_checkout", &[])));
            }
        }
        if let Some(venv) = venv {
            if let Some(why) = self.may_hold_own_files(&venv, settings) {
                let about = [("path", venv.display().to_string()), ("why", why)];
                plan.notes.push(said("gone_venv_stays", &about));
                return plan; // the record stays too, for a second run
            }
            plan.remove
                .push((venv, "Jarvis's Python environment".into()));
        }
        let own_record = PathBuf::from(record::file(place));
        if is_there(&own_record) {
            plan.remove.push((own_record, "the install record".into()));
        }
        plan
    }

    /// Where the installer puts the checkout unless it is told otherwise.
    fn checkout(&self) -> PathBuf {
        format!("{}/checkout", self.place.state).into()
    }

    /// The environment of the checkout this program belongs to, if it is one.
    fn runs_from(&self) -> Option<PathBuf> {
        let venv = Path::new(&self.place.python).parent()?.parent()?;
        (venv.file_name()? == ".venv").then(|| venv.to_owned())
    }

    /// Jarvis's units that are installed or running.
    fn units(&self, record: Option<&Record>, notes: &mut Vec<String>) -> Vec<&'static str> {
        let listed =
            |unit: &str| record.is_none_or(|record| record.units.iter().any(|one| one == unit));
        let others = record.into_iter().flat_map(|record| &record.units);
        for other in others.filter(|unit| !UNITS.contains(&unit.as_str())) {
            notes.push(said("gone_other_unit", &[("unit", quoted(other))]));
        }
        let systemd = Systemd { place: self.place };
        let here = |unit: &&str| {
            is_there(Path::new(&format!("{}/{unit}", self.place.unit_folder())))
                || matches!(
                    &*systemd.state(unit),
                    "active" | "activating" | "reloading" | "failed"
                )
        };
        let units = UNITS.into_iter().filter(|unit| listed(unit));
        units.filter(here).collect()
    }

    /// The environment the installer made, if it is still there and is one.
    fn venv(&self, record: Option<&Record>, notes: &mut Vec<String>) -> Option<PathBuf> {
        let venv = match record {
            Some(record) => record.venv.as_ref()?.into(),
            None => self.checkout().join(".venv"),
        };
        if !is_there(&venv) {
            return None;
        }
        let named = venv.file_name().is_some_and(|name| name == ".venv");
        if venv.is_symlink() || !named || !venv.join("pyvenv.cfg").is_file() {
            let about = [("path", venv.display().to_string())];
            notes.push(said("gone_no_venv", &about));
            return None;
        }
        Some(venv)
    }

    /// The link to `jarvisctl` that the installer made, if it still leads into its environment.
    fn link(&self, record: Option<&Record>, notes: &mut Vec<String>) -> Option<PathBuf> {
        let made = record.and_then(|record| Some((record.link.as_ref()?, record.venv.as_ref()?)));
        let Some((link, venv)) = made else {
            let found = record::link_file(self.place);
            if leads_into(Path::new(&found), &self.checkout().join(".venv")) {
                notes.push(said("gone_link_of_user", &[("path", found)]));
            }
            return None;
        };
        let path = Path::new(link);
        if !is_there(path) {
            return None;
        }
        if !leads_into(path, Path::new(venv)) {
            notes.push(said("gone_link_elsewhere", &[("path", link.clone())]));
            return None;
        }
        Some(path.to_owned())
    }

    /// What is always kept and where it is: the settings, the data and the models.
    fn of_the_user(&self, settings: Option<&Map<String, Value>>) -> Vec<(String, PathBuf)> {
        let place = self.place;
        let kept = [
            ("keeps_config", place.config.clone()),
            ("keeps_state", place.state.clone()),
            ("keeps_models", self.models(settings)),
        ];
        let kept = kept.map(|(what, path)| (said(what, &[]), PathBuf::from(path)));
        kept.into_iter()
            .filter(|(_, path)| is_there(path))
            .collect()
    }

    /// Why files of the user may be in the environment `venv`, if anything says so. Without settings
    /// that can be read nobody knows what they name in there.
    fn may_hold_own_files(
        &self,
        venv: &Path,
        settings: Option<&Map<String, Value>>,
    ) -> Option<String> {
        let Some(settings) = settings else {
            return Some(said("venv_unknown", &[]));
        };
        let place = real(venv);
        let kept = [
            self.models(Some(settings)),
            workspace::folder(settings, &self.place.folders.home),
            self.place.config.clone(),
            self.place.state.clone(),
        ];
        if kept
            .iter()
            .any(|kept| real(Path::new(kept)).starts_with(&place))
        {
            return Some(said("venv_holds_own", &[]));
        }
        let strata = Strata::of(settings, Mode::Normal);
        let mut named = vec![Value::Object(settings.clone())];
        for run in [&strata.run_config, &strata.coding_run_config] {
            let Some(path) = set(run) else { continue };
            let read = fs::read_to_string(path).ok();
            match read.and_then(|text| serde_json::from_str(&text).ok()) {
                Some(run) => named.push(run),
                None => return Some(said("venv_run_unknown", &[("path", path.to_owned())])),
            }
        }
        if named.iter().any(|value| names_a_part_of(&place, value)) {
            return Some(said("venv_holds_own", &[]));
        }
        let listed = fs::read_dir(venv).and_then(|parts| {
            parts
                .map(|part| Ok(part?.path()))
                .collect::<io::Result<_>>()
        });
        let mut parts: Vec<PathBuf> = match listed {
            Ok(parts) => parts,
            Err(error) => return Some(trouble(&error, &venv.display().to_string())),
        };
        parts.sort();
        let other = parts.iter().find_map(|part| {
            let name = part.file_name()?.to_string_lossy();
            let usual = if part.is_dir() {
                VENV_FOLDERS
            } else {
                VENV_FILES
            };
            (!part.is_symlink() && !usual.contains(&&*name)).then(|| name.into_owned())
        });
        other.map(|part| said("venv_other_part", &[("part", part)]))
    }

    /// The folder with the models: the one of the settings, else the usual one.
    fn models(&self, settings: Option<&Map<String, Value>>) -> String {
        let named = settings.and_then(|all| all["data_dir"].as_str());
        named.map_or_else(
            || format!("{}/jarvis-host", self.place.data_home),
            str::to_owned,
        )
    }

    fn show(&mut self, plan: &Plan) {
        let by = match plan.recorded {
            true => "gone_by_record",
            false => "gone_by_name",
        };
        self.talk.line(&said(by, &[]));
        if !plan.units.is_empty() {
            self.talk.line(&said("gone_units", &[]));
            for unit in &plan.units {
                self.talk.line(&format!("  {unit}"));
            }
        }
        for (title, paths) in [("Removes:", &plan.remove), ("Keeps:", &plan.keep)] {
            if !paths.is_empty() {
                self.talk.line(title);
            }
            for (path, about) in paths {
                self.talk.line(&format!("  {}  ({about})", path.display()));
            }
        }
        for note in &plan.notes {
            self.talk.note(note);
        }
    }

    /// Asks the user. Returns the exit code when the answer is no.
    fn refused(&mut self) -> Option<i32> {
        let Some(ask) = &mut self.ask else {
            self.talk.warn(&said("gone_ask", &[]));
            return Some(2);
        };
        let typed = ask(&said("gone_question", &[("word", CONFIRM.into())]));
        if typed.trim().to_lowercase() == CONFIRM {
            return None;
        }
        self.talk.line("Nothing was removed.");
        Some(1)
    }

    /// Stops the units and then removes what the plan lists. When one does not stop, nothing goes.
    fn remove(&mut self, plan: &Plan, answer: &mut Value) -> Vec<Failure> {
        let place = self.place;
        let systemd = Systemd { place };
        let mut failed = Vec::new();
        let mut stopped = Vec::new();
        for unit in &plan.units {
            let there = is_there(Path::new(&format!("{}/{unit}", place.unit_folder())));
            let args: &[&str] = match there {
                true => &["disable", "--now", unit],
                false => &["stop", unit],
            };
            if systemd.run(args, self.talk) == 0 {
                stopped.push(*unit);
                self.talk.check(&format!("stopped {unit}"), None);
            } else {
                let why = said("gone_unstopped", &[]);
                let what = (*unit).to_owned();
                failed.push(Failure { what, why });
            }
        }
        answer["stopped"] = stopped.into();
        if !failed.is_empty() {
            return failed;
        }
        systemd.reset_failed(&plan.units, self.talk);
        let own_record = PathBuf::from(record::file(place));
        let mut removed = Vec::new();
        for (path, what) in &plan.remove {
            if *path == own_record && !failed.is_empty() {
                continue; // a second run needs it to know what is left
            }
            let name = path.display().to_string();
            match delete(path) {
                Ok(()) => {
                    self.talk.check(&format!("removed {what}: {name}"), None);
                    removed.push(name);
                }
                Err(error) => {
                    let why = trouble(&error, &name);
                    failed.push(Failure { what: name, why });
                }
            }
        }
        answer["removed"] = removed.into();
        if !plan.units.is_empty() {
            systemd.run(&["daemon-reload"], self.talk);
        }
        failed
    }
}

/// Whether a text in `value`, settings or a run config, has the path of something in `place`.
fn names_a_part_of(place: &Path, value: &Value) -> bool {
    match value {
        Value::Object(parts) => parts.values().any(|part| names_a_part_of(place, part)),
        Value::Array(parts) => parts.iter().any(|part| names_a_part_of(place, part)),
        // `--mmproj=/a` and `/a:0.5,/b:1` hold a path, too.
        Value::String(text) => [&**text]
            .into_iter()
            .chain(text.split([',', '=']))
            .any(|part| {
                part.starts_with('/')
                    && !part.contains('\0')
                    && real(Path::new(part)).starts_with(place)
            }),
        _ => false,
    }
}

/// Whether there is anything at `path`, a link that leads nowhere included.
fn is_there(path: &Path) -> bool {
    fs::symlink_metadata(path).is_ok()
}

/// Whether `link` is a link to something below `folder`.
fn leads_into(link: &Path, folder: &Path) -> bool {
    let folder = real(folder);
    record::target(link).is_some_and(|target| target != folder && target.starts_with(folder))
}

/// Removes a file, a link, or a folder with all that is in it. It follows no link.
fn delete(path: &Path) -> io::Result<()> {
    let removed = match fs::symlink_metadata(path) {
        Ok(found) if found.is_dir() => fs::remove_dir_all(path),
        Ok(_) => fs::remove_file(path),
        Err(error) => Err(error),
    };
    match removed {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        removed => removed,
    }
}
