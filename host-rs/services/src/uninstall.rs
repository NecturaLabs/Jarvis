//! `jarvisctl uninstall`: stops and removes what Jarvis installed (ADR 0019).
//!
//! What goes is what the install record lists. An install from before the record goes by the names
//! Jarvis installs under. The settings, the state and the models go only with an option of their
//! own, and never what is not Jarvis's: the checkout, the workspace, Strata and the user's models.

use std::{
    collections::BTreeSet,
    fs, io,
    path::{Path, PathBuf},
};

use jarvis_settings::{
    folders::{pure, real},
    words::quoted,
};
use serde_json::{Map, Value, json};

use crate::{
    Refused,
    contract::said,
    lifecycle::Talk,
    place::Place,
    python::trouble,
    record::{self, Record},
    runconfig::{paths_in, read_run_config},
    setup::{TIMER, UPDATE},
    strata::{Mode, Role, Strata, set},
    systemd::Systemd,
    units::{JARVIS, SPEECH, STRATA},
    workspace,
};

/// In the order they stop: the timer before the update it starts, the voice before its model.
const UNITS: [&str; 5] = [TIMER, UPDATE, JARVIS, SPEECH, STRATA];
/// What Jarvis keeps in a folder for models that is the user's own.
const IN_SHARED_MODELS: [&str; 7] = [
    "wake",
    "vad",
    "voices",
    "plugins",
    "azure-wake",
    "sing",
    "speech-test",
];
/// What the user types to go on.
const CONFIRM: &str = "yes";

/// The options of the command.
#[derive(Clone, Copy, Debug, Default)]
pub struct Asked {
    /// Goes on without a question.
    pub yes: bool,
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
}

/// What decides which of the user's data goes.
struct OfData<'a> {
    asked: Asked,
    settings: Option<&'a Map<String, Value>>,
    record: Option<&'a Record>,
    /// Which models are the user's.
    known: bool,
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
    /// command tells an agent.
    pub fn run(&mut self, asked: Asked) -> (i32, Value) {
        let plan = self.plan(asked);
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
            answer["done"] = true.into();
            return (0, answer);
        }
        if !asked.yes
            && let Some(code) = self.refused()
        {
            return (code, answer);
        }
        let failed = self.remove(&plan, asked, &mut answer);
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
            return (1, answer);
        }
        self.talk.line("Jarvis is uninstalled.");
        (0, answer)
    }

    fn plan(&self, asked: Asked) -> Plan {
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
        let runs_from = self.runs_from();
        if let Some(own) = &runs_from
            && venv.as_ref() != Some(own)
        {
            let about = [("path", own.display().to_string())];
            plan.notes.push(said("gone_runs_from", &about));
        }
        if let Some(link) = self.link(record, &mut plan.notes) {
            plan.remove
                .push((link, "the jarvisctl command link".into()));
        }
        let mut protected = vec![record::file(place).into(), self.checkout()];
        protected.extend(settings.into_iter().flat_map(|all| self.of_the_user(all)));
        let served = match settings {
            _ if !(asked.remove_config || asked.remove_data || asked.remove_models) => Some(vec![]),
            Some(settings) => served_files(settings, &mut plan.notes),
            None => None,
        };
        let known = served.is_some();
        protected.extend(served.into_iter().flatten().map(PathBuf::from));
        let made = record.and_then(|record| record.venv.as_ref());
        let checkouts = made.map(PathBuf::from).into_iter().chain(runs_from);
        protected.extend(checkouts.filter_map(|venv| venv.parent().map(Path::to_owned)));
        let about = OfData {
            asked,
            settings,
            record,
            known,
        };
        self.data(&mut plan, &about, protected);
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

    /// What the settings name that Jarvis never made: the workspace, Strata, and the user's own
    /// models for speech.
    fn of_the_user(&self, settings: &Map<String, Value>) -> Vec<PathBuf> {
        let strata = Strata::of(settings, Mode::Normal);
        let text = |value: &Value| value.as_str().unwrap_or_default().to_owned();
        let audio = &settings["audio"];
        let mut named = vec![
            workspace::folder(settings, &self.place.folders.home),
            strata.home,
            strata.run_config,
            strata.coding_run_config,
            text(&audio["transcribe_model"]),
            text(&audio["azure_keyword_model"]),
        ];
        let voices = audio["rvc"]["voices"].as_object();
        for voice in voices.into_iter().flat_map(Map::values) {
            named.extend([text(&voice["model"]), text(&voice["index"])]);
        }
        named.retain(|path| path.starts_with('/'));
        named.iter().map(|path| pure(path).into()).collect()
    }

    /// Adds the user's data that an option names to what goes, and the rest to what stays. Unless it
    /// is `known` which models are the user's, every folder with models stays.
    fn data(&self, plan: &mut Plan, about: &OfData<'_>, mut protected: Vec<PathBuf>) {
        let place = self.place;
        let OfData {
            asked,
            settings,
            record,
            known,
        } = *about;
        let usual = format!("{}/jarvis-host", place.data_home);
        let named = settings.and_then(|all| all["data_dir"].as_str());
        let models = pure(named.unwrap_or(&usual));
        let own = [usual, format!("{}/models", place.state)];
        let folders = [
            (asked.remove_config, &place.config, "config"),
            (asked.remove_data, &place.state, "state"),
            (asked.remove_models, &models, "models"),
        ];
        let mut keep: Vec<(&String, &str)> = Vec::new();
        let stays = folders.into_iter().filter(|(goes, ..)| !goes);
        let stays = stays.map(|(_, folder, what)| (folder, what));
        let unknown = [&models, &own[0], &own[1]].map(|folder| (folder, "unknown"));
        for (folder, why) in stays.chain(unknown.into_iter().filter(|_| !known)) {
            if !keep.iter().any(|(kept, _)| *kept == folder) {
                keep.push((folder, why));
            }
        }
        for (folder, why) in &keep {
            let folder = PathBuf::from(folder);
            if is_there(&folder) {
                protected.push(folder.clone());
                plan.keep.push((folder, said(&format!("keeps_{why}"), &[])));
            }
        }
        // As written and with links followed.
        let links: Vec<_> = protected.iter().map(|path| real(path)).collect();
        protected.extend(links);
        for (goes, folder, what) in folders {
            if !goes || keep.iter().any(|(kept, _)| *kept == folder) {
                continue;
            }
            let made = record.is_some_and(|record| record.folders.contains(folder));
            let parts = if what != "models" || own.contains(folder) || made {
                vec![PathBuf::from(folder)]
            } else {
                let about = [("path", folder.clone())];
                plan.notes.push(said("gone_shared_models", &about));
                let parts = IN_SHARED_MODELS.iter();
                parts.map(|part| Path::new(folder).join(part)).collect()
            };
            for part in parts {
                let found = without(&part, &protected);
                let found = found.into_iter().map(|path| (path, what.to_owned()));
                plan.remove.extend(found);
            }
        }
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
    fn remove(&mut self, plan: &Plan, asked: Asked, answer: &mut Value) -> Vec<Failure> {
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
        if asked.remove_data && failed.is_empty() {
            // Goes only when it is empty.
            let _ = fs::remove_dir(&place.state);
        }
        failed
    }
}

/// All that the run configs of both modes name, or `None`, with a note, when one cannot be read. The
/// run config of a model that another computer serves now still names files of the user.
fn served_files(settings: &Map<String, Value>, notes: &mut Vec<String>) -> Option<Vec<String>> {
    let mut strata = Strata::of(settings, Mode::Normal);
    strata.mode = Role::Local;
    let mut paths = vec![strata.run_config.clone(), strata.coding_run_config.clone()];
    paths.dedup();
    let mut named = Vec::new();
    let mut known = true;
    for path in paths.into_iter().filter(|path| set(path).is_some()) {
        strata.run_config = path;
        match read_run_config(&strata) {
            Ok(run) => run
                .data
                .values()
                .for_each(|part| paths_in(part, &mut named)),
            Err(Refused(why)) => {
                notes.push(why);
                known = false;
            }
        }
    }
    known.then_some(named)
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

/// What to remove for `folder`: itself, or those of its parts that hold nothing `protected`.
fn without(folder: &Path, protected: &[PathBuf]) -> Vec<PathBuf> {
    if !is_there(folder) {
        return Vec::new();
    }
    // Reached through a link, it holds files that are protected by their real path. Where it is a
    // link itself, only the link would go.
    let names = [folder.to_owned(), record::real_place(folder)];
    let inside: Vec<_> = protected
        .iter()
        .filter(|path| names.iter().any(|name| path.starts_with(name)))
        .cloned()
        .collect();
    if inside.is_empty() {
        return vec![folder.to_owned()];
    }
    if inside.iter().any(|path| names.contains(path)) || folder.is_symlink() || !folder.is_dir() {
        return Vec::new();
    }
    let parts = fs::read_dir(folder).into_iter().flatten().flatten();
    let parts: BTreeSet<_> = parts.map(|part| part.path()).collect();
    let parts = parts.iter().flat_map(|part| without(part, &inside));
    parts.collect()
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
