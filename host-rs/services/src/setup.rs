//! `jarvisctl setup`: writes the settings, the key, the profile and the units of one of three
//! roles: all of Jarvis here, only the model server here, or a client of one elsewhere.

use std::{
    env, fs, io, net::ToSocketAddrs as _, os::unix::fs::symlink, path::Path, sync::LazyLock,
};

use jarvis_settings::{
    folders::{expanded, pure, real},
    is_private_address, is_this_computer, parse,
    words::strip,
};
use regex::Regex;
use rustls::{
    RootCertStore,
    pki_types::{CertificateDer, pem::PemObject as _},
};
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::{
    NotWritten, Refused,
    contract::said,
    files, keys,
    lifecycle::Talk,
    mode::{self, NotHeld},
    place::Place,
    profile::{due_expert_seed, seed_expert_profile, strata_profile, write_strata_profile},
    python::trouble,
    record::{self, Record},
    saving::NotSaved,
    strata::{Mode, Role, Strata, set},
    systemd::Systemd,
    terminal::NoKey,
    units::{self, JARVIS, SPEECH, STRATA},
    workspace,
};

/// The units of updates, which run by a timer.
pub(crate) const TIMER: &str = "jarvis-update.timer";
pub(crate) const UPDATE: &str = "jarvis-update.service";
/// The engines of Voxtype whose model is one file, beside Whisper's.
const FILE_ENGINES: [&str; 3] = ["parakeet", "cohere", "gguf"];
/// The code of a command that was called wrongly or cannot go on.
const REFUSED: i32 = 2;
/// The code of a program that Ctrl+C ended.
const INTERRUPTED: i32 = 130;

/// What the command was asked: its options, as `contracts/jarvisctl.json` names them.
#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Asked {
    pub remote: Option<String>,
    pub backend: bool,
    pub local: bool,
    pub listen: Option<String>,
    pub ssh_target: Option<String>,
    pub tls_ca: Option<String>,
    pub allow_plain_http: bool,
    pub spotify_client_id: Option<String>,
    pub data_dir: Option<String>,
    pub strata_home: Option<String>,
    pub strata_components_parent: Option<String>,
    pub run_config: Option<String>,
    pub coding_run_config: Option<String>,
    pub name: Option<String>,
    pub personality: Option<String>,
    pub traits: Option<String>,
    pub address: Option<String>,
    pub mic: Option<String>,
    pub enable: bool,
    /// Asks only whether a run config is set.
    pub has_run_config: bool,
    /// The installer calls, so its environment and its link go into the record.
    pub from_installer: bool,
    pub update_branch: Option<String>,
    pub strata_vram_reserve_mib: Option<i64>,
}

/// A change of the settings: the way to a key, and its value. Null is the default.
type Change = (&'static [&'static str], Value);

/// Why setup ends early.
enum Stop {
    Refused(String),
    /// A setting would not be right. The reason is in the words of this program's own reader.
    Settings(String),
    /// A file cannot be read or written.
    Files,
    Interrupted,
}

impl From<Refused> for Stop {
    fn from(refused: Refused) -> Self {
        Self::Refused(refused.0)
    }
}

impl From<io::Error> for Stop {
    fn from(_: io::Error) -> Self {
        Self::Files
    }
}

impl From<NotWritten> for Stop {
    fn from(error: NotWritten) -> Self {
        match error {
            NotWritten::Refused(why) => why.into(),
            NotWritten::File(_) => Self::Files,
        }
    }
}

impl From<NotHeld> for Stop {
    fn from(error: NotHeld) -> Self {
        match error {
            NotHeld::Busy(why) => why.into(),
            NotHeld::File(error) => error.into(),
        }
    }
}

impl From<NotSaved> for Stop {
    fn from(error: NotSaved) -> Self {
        match error {
            NotSaved::Refused(refused) => refused.into(),
            NotSaved::File(error) => error.into(),
        }
    }
}

fn refused(name: &str) -> Stop {
    Stop::Refused(said(name, &[]))
}

/// The settings a setup starts from and those it leads to.
struct Plan<'a> {
    asked: &'a Asked,
    changes: Vec<Change>,
    /// All settings, with the changes.
    values: Map<String, Value>,
}

impl Plan<'_> {
    fn strata(&self, mode: Mode) -> Strata {
        Strata::of(&self.values, mode)
    }

    fn text(&self, section: &str, key: &str) -> &str {
        self.values[section][key].as_str().unwrap_or_default()
    }

    fn is_on(&self, section: &str, key: &str) -> bool {
        self.values[section][key] == true
    }
}

/// Sets Jarvis up.
pub struct Setup<'a> {
    pub place: &'a Place,
    pub talk: &'a mut dyn Talk,
    /// Where relative paths start.
    pub here: String,
    /// Gets the key of the server on another computer from the user.
    pub key: &'a mut dyn FnMut() -> Result<String, NoKey>,
    /// The addresses of a host name.
    pub resolve: &'a dyn Fn(&str) -> Vec<String>,
}

/// The addresses the system finds for a host name; none when it finds none.
pub fn resolved(host: &str) -> Vec<String> {
    let found = (host, 0).to_socket_addrs().into_iter().flatten();
    found.map(|address| address.ip().to_string()).collect()
}

/// The folder this program was started in.
pub fn here() -> String {
    let here = env::current_dir().ok();
    let here = here.and_then(|here| here.into_os_string().into_string().ok());
    here.unwrap_or_else(|| "/".into())
}

impl Setup<'_> {
    /// Does what was asked and returns the exit code.
    pub fn run(&mut self, asked: &Asked) -> i32 {
        match self.go(asked) {
            Ok(code) => code,
            Err(Stop::Refused(why) | Stop::Settings(why)) => {
                self.talk.warn(&why);
                REFUSED
            }
            Err(Stop::Files) => {
                self.talk.warn(&said("setup_files", &[]));
                REFUSED
            }
            Err(Stop::Interrupted) => INTERRUPTED,
        }
    }

    /// Whether every setting that is asked for would be right. It only looks.
    pub fn is_right(&self, asked: &Asked) -> bool {
        asked.has_run_config || !matches!(self.planned(asked), Err(Stop::Settings(_)))
    }

    fn go(&mut self, asked: &Asked) -> Result<i32, Stop> {
        if asked.has_run_config {
            let old = Strata::of(&self.place.settings()?.values, Mode::Normal);
            let missing = old.mode == Role::Local && set(&old.run_config).is_none();
            return Ok(missing.into());
        }
        let (role, plan) = self.planned(asked)?;
        match role {
            Role::Local => self.local(&plan),
            Role::Remote => self.remote(&plan),
            Role::Backend => self.backend(&plan),
        }
    }

    /// What the settings are to be, and the role they lead to.
    fn planned<'a>(&self, asked: &'a Asked) -> Result<(Role, Plan<'a>), Stop> {
        let now = self.place.settings()?.values;
        let old = Strata::of(&now, Mode::Normal);
        let role = match asked {
            Asked {
                remote: Some(_), ..
            } => Role::Remote,
            Asked { backend: true, .. } => Role::Backend,
            Asked { local: true, .. } => Role::Local,
            _ => old.mode,
        };
        let mut changes = self.of_role(asked, role, &old)?;
        changes.extend(self.of_persona(asked)?);
        changes.extend(self.of_the_rest(asked)?);
        if role != Role::Local {
            changes.push((&["model", "base_url"], Value::Null));
        }
        let text = self.place.settings_text()?;
        let changed = jarvis_settings::write::changed(&text, &changes, &self.place.folders);
        let new = changed.and_then(|text| parse(&text, &self.place.folders));
        let new = new.map_err(|why| Stop::Settings(said("setup_refused", &[("why", why.said)])))?;
        let plan = Plan {
            asked,
            changes: as_read(changes, &new.values),
            values: new.values,
        };
        Ok((role, plan))
    }

    /// A path as it is from every folder. An empty one unsets the key.
    fn whole(&self, path: &str) -> Result<Value, Stop> {
        if path.is_empty() {
            return Ok(Value::Null);
        }
        let path = pure(path);
        let long = expanded(&path, &self.place.folders.home);
        let long = long.and_then(|long| long.into_os_string().into_string().ok());
        let Some(long) = long else {
            return Err(Stop::Refused(said("setup_no_user", &[("path", path)])));
        };
        let long = match long.starts_with('/') {
            true => pure(&long),
            false => pure(&format!("{}/{long}", self.here)),
        };
        // What `..` leaves depends on the links before it, so those are followed; no others are.
        let up = match long.strip_suffix("/..") {
            Some(_) => Some((long.as_str(), "")),
            None => long
                .rfind("/../")
                .map(|at| (&long[..at + 3], &long[at + 4..])),
        };
        let Some((before, after)) = up else {
            return Ok(long.into());
        };
        let whole = real(Path::new(before)).join(after);
        Ok(pure(&whole.to_string_lossy()).into())
    }

    fn of_role(&self, asked: &Asked, role: Role, old: &Strata) -> Result<Vec<Change>, Stop> {
        if role != Role::Backend && (asked.listen.is_some() || asked.ssh_target.is_some()) {
            return Err(refused("setup_backend_only"));
        }
        if role != Role::Remote && (asked.tls_ca.is_some() || asked.allow_plain_http) {
            return Err(refused("setup_remote_only"));
        }
        let name = match role {
            Role::Local => "local",
            Role::Remote => "remote",
            Role::Backend => "backend",
        };
        let mut changes: Vec<Change> = vec![(&["strata", "mode"], name.into())];
        let new_server = asked.remote.as_ref().is_some_and(|url| *url != old.url);
        if role != Role::Remote || new_server {
            changes.push((&["strata", "tls_ca"], Value::Null));
            changes.push((&["strata", "allow_plain_http"], Value::Null));
        }
        if role != Role::Remote {
            changes.push((&["strata", "url"], Value::Null));
            changes.push((&["strata", "remote_pictures"], Value::Null));
        }
        if role != Role::Backend {
            changes.push((&["strata", "listen"], Value::Null));
        }
        if let Some(listen) = &asked.listen {
            changes.push((&["strata", "listen"], listen.as_str().into()));
        }
        if let Some(url) = &asked.remote {
            changes.push((&["strata", "url"], url.as_str().into()));
        }
        if let Some(path) = &asked.tls_ca {
            changes.push((&["strata", "tls_ca"], self.whole(path)?));
        }
        if asked.allow_plain_http {
            changes.push((&["strata", "allow_plain_http"], true.into()));
        }
        Ok(changes)
    }

    /// What is asked of `[persona]`, checked by itself: its errors come without the words around
    /// those of the whole file.
    fn of_persona(&self, asked: &Asked) -> Result<Vec<Change>, Stop> {
        let traits = asked.traits.as_ref().map(|all| {
            let each = all.split(';').map(strip).filter(|one| !one.is_empty());
            each.collect::<Vec<_>>().into()
        });
        let text = |value: &Option<String>| value.as_deref().map(Value::from);
        let given: [(&'static [&'static str], Option<Value>); 4] = [
            (&["persona", "name"], text(&asked.name)),
            (&["persona", "personality"], text(&asked.personality)),
            (&["persona", "traits"], traits),
            (&["persona", "address"], text(&asked.address)),
        ];
        let given = given
            .into_iter()
            .filter_map(|(key, value)| Some((key, value?)));
        let changes: Vec<Change> = given.collect();
        match jarvis_settings::write::changed("", &changes, &self.place.folders) {
            Ok(_) => Ok(changes),
            Err(why) => Err(Stop::Settings(
                why.reasons.into_iter().next().unwrap_or(why.said),
            )),
        }
    }

    fn of_the_rest(&self, asked: &Asked) -> Result<Vec<Change>, Stop> {
        let text = |value: &Option<String>| value.as_deref().map(Value::from);
        let path = |value: &Option<String>| -> Result<Option<Value>, Stop> {
            value.as_deref().map(|path| self.whole(path)).transpose()
        };
        let given: [(&'static [&'static str], Option<Value>); 9] = [
            (&["spotify", "client_id"], text(&asked.spotify_client_id)),
            (&["data_dir"], path(&asked.data_dir)?),
            (&["strata", "home"], path(&asked.strata_home)?),
            (
                &["strata", "components_parent"],
                path(&asked.strata_components_parent)?,
            ),
            (&["strata", "run_config"], path(&asked.run_config)?),
            (
                &["strata", "coding_run_config"],
                path(&asked.coding_run_config)?,
            ),
            (&["audio", "source"], text(&asked.mic)),
            (&["update", "branch"], text(&asked.update_branch)),
            (
                &["strata", "vram_reserve_mib"],
                asked.strata_vram_reserve_mib.map(Value::from),
            ),
        ];
        let given = given
            .into_iter()
            .filter_map(|(key, value)| Some((key, value?)));
        Ok(given.collect())
    }

    /// All of Jarvis is on this computer.
    fn local(&mut self, plan: &Plan<'_>) -> Result<i32, Stop> {
        let place = self.place;
        let has_run_config = set(&plan.strata(Mode::Normal).run_config).is_some();
        if has_run_config {
            self.check(plan)?;
        }
        keys::ensure(&plan.strata(Mode::Normal), place)?;
        place.save(&plan.changes)?;
        self.make_workspace(plan);
        let config = place.settings_file();
        if !has_run_config {
            self.record(plan, &[])?;
            self.talk.say_of("config", &config);
            self.talk.line(&said("setup_next", &[]));
            return Ok(if plan.asked.enable { REFUSED } else { 0 });
        }
        let (profile, mut written) = {
            // Not in the middle of a switch of modes, which writes them too.
            let _held = mode::lock(place)?;
            let (served, profile) = self.write_profiles(plan)?;
            let voice = units::jarvis_unit(place, false, pinned(plan, place))?;
            let texts = [
                (STRATA, units::strata_unit(&served, place)?),
                (JARVIS, voice),
            ];
            (profile, units::write(place, &texts)?)
        };
        let (speech, failed) = self.speech_unit(plan)?;
        let mut names = vec![STRATA, JARVIS];
        if let Some(path) = speech {
            names.push(SPEECH);
            written.push(path);
        }
        self.record(plan, &names)?;
        self.talk.say_of("config", &config);
        self.talk.say_of("strata profile", &profile);
        self.talk.say_of("units", &written.join(", "));
        let started = self.start(&names, plan.asked.enable);
        let code = if started == 0 { failed } else { started };
        self.say_spotify(plan, code);
        Ok(code)
    }

    /// Makes everything that a local setup writes without writing it, so that nothing is saved
    /// which cannot be served.
    fn check(&self, plan: &Plan<'_>) -> Result<(), Refused> {
        let place = self.place;
        for mode in [Mode::Normal, Mode::Coding] {
            strata_profile(&plan.strata(mode), place)?;
        }
        let served = plan.strata(mode::current(place));
        due_expert_seed(&served, place)?;
        if plan.asked.coding_run_config.is_some() {
            due_expert_seed(&plan.strata(Mode::Coding), place)?;
        }
        units::strata_unit(&served, place)?;
        units::jarvis_unit(place, false, 0)?;
        units::speech_unit(place)?;
        units::require_ours(place, &[STRATA, JARVIS])?;
        self.own_speech(plan)
    }

    /// Refuses when the unit of the process that speaks is wanted and somebody else wrote one.
    fn own_speech(&self, plan: &Plan<'_>) -> Result<(), Refused> {
        match plan.is_on("audio", "speech_process") {
            true => units::require_ours(self.place, &[SPEECH]),
            false => Ok(()),
        }
    }

    /// Writes the profile of the mode Jarvis is in. What the other mode's learned experts start
    /// from is copied, too, so that the first switch finds it; if it cannot be, that is only said.
    fn write_profiles(&mut self, plan: &Plan<'_>) -> Result<(Strata, String), Stop> {
        let now = mode::current(self.place);
        let served = plan.strata(now);
        let profile = write_strata_profile(&served, self.place)?;
        let (other, name) = match now {
            Mode::Normal => (Mode::Coding, "coding"),
            Mode::Coding => (Mode::Normal, "normal"),
        };
        if let Err(why) = seed_expert_profile(&plan.strata(other), self.place) {
            let about = [("mode", name.to_owned()), ("why", why.0)];
            self.talk.warn(&said("setup_other_mode", &about));
        }
        Ok((served, profile))
    }

    /// The model server is on another computer.
    fn remote(&mut self, plan: &Plan<'_>) -> Result<i32, Stop> {
        let place = self.place;
        let strata = plan.strata(Mode::Normal);
        if let Some(path) = set(&strata.tls_ca)
            && !holds_certificates(path)
        {
            return Err(Stop::Files);
        }
        if !self.is_private(&strata.far_host()) {
            return Err(refused("far_not_private"));
        }
        units::require_ours(place, &[JARVIS])?;
        self.own_speech(plan)?;
        // Another server always needs its key again. A setup of the same one keeps the key.
        let new_key = match plan.asked.remote {
            Some(_) => Some(self.asked_key()?),
            None => {
                let known = keys::read(&strata, place)?;
                known.ok_or_else(|| refused("key_file_missing"))?;
                None
            }
        };
        let unit = {
            let _held = mode::lock(place)?;
            let text = units::jarvis_unit(place, true, 0)?;
            let unit = units::write(place, &[(JARVIS, text)])?.concat();
            if let Some(key) = new_key {
                keys::keep(&key, &strata, place)?;
            }
            place.save(&plan.changes)?;
            unit
        };
        self.make_workspace(plan);
        let (speech, failed) = self.speech_unit(plan)?;
        let mut names = vec![JARVIS];
        names.extend(speech.map(|_| SPEECH));
        self.record(plan, &names)?;
        self.talk.say_of("config", &place.settings_file());
        self.talk.say_of("voice unit", &unit);
        let code = match self.start_anew(JARVIS, &names, plan.asked.enable) {
            0 => failed,
            code => code,
        };
        self.say_spotify(plan, code);
        Ok(code)
    }

    /// Whether every address of a host is on this computer or a private network.
    fn is_private(&self, host: &str) -> bool {
        if host.parse::<std::net::IpAddr>().is_ok() {
            return is_private_address(host);
        }
        let found = (self.resolve)(host);
        !found.is_empty() && found.iter().all(|address| is_private_address(address))
    }

    fn asked_key(&mut self) -> Result<String, Stop> {
        let text = (self.key)().map_err(|why| match why {
            NoKey::Shown => refused("key_no_echo"),
            NoKey::Interrupted => Stop::Interrupted,
            NoKey::File(_) => Stop::Files,
        })?;
        keys::given(&text).ok_or_else(|| refused("key_missing"))
    }

    /// Only the model server is here, for a Jarvis on another computer.
    fn backend(&mut self, plan: &Plan<'_>) -> Result<i32, Stop> {
        let place = self.place;
        let strata = plan.strata(Mode::Normal);
        let command = client_command(&strata, place, plan.asked.ssh_target.as_deref())?;
        let (profile, unit) = {
            let _held = mode::lock(place)?;
            if Path::new(&format!("{}/{JARVIS}", place.unit_folder())).exists() {
                return Err(refused("backend_has_voice"));
            }
            strata_profile(&strata, place)?;
            units::require_ours(place, &[STRATA])?;
            let text = units::strata_unit(&strata, place)?;
            keys::ensure(&strata, place)?;
            let profile = write_strata_profile(&strata, place)?;
            let unit = units::write(place, &[(STRATA, text)])?.concat();
            place.save(&plan.changes)?;
            (profile, unit)
        };
        self.record(plan, &[STRATA])?;
        self.talk.say_of("config", &place.settings_file());
        self.talk.say_of("strata profile", &profile);
        self.talk.say_of("backend unit", &unit);
        if !is_this_computer(&strata.listen) {
            self.talk.line(&said("backend_in_clear", &[]));
        }
        let on_the_client = match plan.asked.ssh_target {
            Some(_) => "on_the_client",
            None => "on_the_client_replace",
        };
        self.talk.line(&said(on_the_client, &[]));
        self.talk.line(&command);
        Ok(self.start_anew(STRATA, &[STRATA], plan.asked.enable))
    }

    fn make_workspace(&mut self, plan: &Plan<'_>) {
        let folder = workspace::folder(&plan.values, &self.place.folders.home);
        match workspace::trouble(Path::new(&folder), true) {
            Some(why) => {
                let about = [("folder", folder), ("why", why)];
                self.talk.warn(&said("workspace_unusable", &about));
            }
            None => self.talk.say_of("workspace", &folder),
        }
    }

    /// Writes the unit of the process that speaks when the settings want one, and takes it away
    /// otherwise. Returns its file if it is wanted, and 1 when systemd did not do its part. A unit
    /// that could not be stopped keeps its file and its place in the record, and one that somebody
    /// else wrote is left alone.
    fn speech_unit(&mut self, plan: &Plan<'_>) -> Result<(Option<String>, i32), Stop> {
        let place = self.place;
        if plan.is_on("audio", "speech_process") {
            let text = units::speech_unit(place)?;
            let path = units::write(place, &[(SPEECH, text)])?.concat();
            // This starts nothing: the voice service and Jarvis Web bring it up.
            return Ok((Some(path), self.told("enable", &["enable", SPEECH])));
        }
        let path = format!("{}/{SPEECH}", place.unit_folder());
        if Path::new(&path).is_file() && units::is_ours(&path, SPEECH) {
            if self.told("stop", &["disable", "--now", SPEECH]) != 0 {
                return Ok((None, 1));
            }
            fs::remove_file(&path)?;
            if let Err(error) = record::drop_unit(place, SPEECH) {
                let why = trouble(&error, &record::file(place));
                self.talk.warn(&said("record_not_updated", &[("why", why)]));
            }
            self.talk.line(&said("speech_gone", &[]));
        }
        Ok((None, 0))
    }

    /// Tells systemd something about the process that speaks. Returns 1 when that fails.
    fn told(&mut self, what: &str, args: &[&str]) -> i32 {
        let systemd = Systemd { place: self.place };
        if systemd.run(args, self.talk) == 0 {
            return 0;
        }
        let about = [("what", what.to_owned()), ("unit", SPEECH.to_owned())];
        self.talk.warn(&said("setup_unit", &about));
        1
    }

    /// Has systemd read the units and, if asked, start them.
    fn start(&mut self, names: &[&str], enable: bool) -> i32 {
        let systemd = Systemd { place: self.place };
        let mut steps = vec![vec!["daemon-reload"]];
        if enable {
            // One that reached its limit of starts refuses to start until this.
            steps.push([&["reset-failed"], names].concat());
            steps.push([&["enable", "--now"], names].concat());
        }
        for step in steps {
            let is_seen = step[0] != "reset-failed";
            let why = match systemd.tried(&step, is_seen) {
                Ok(is_done) if is_done || !is_seen => continue,
                Ok(_) => said("setup_units", &[("what", step[0].to_owned())]),
                Err(why) => said("no_systemctl", &[("why", why)]),
            };
            self.talk.warn(&why);
            return 1;
        }
        0
    }

    /// As [`Self::start`]. A unit that ran already is started again, to run with what is new.
    fn start_anew(&mut self, unit: &str, names: &[&str], enable: bool) -> i32 {
        let systemd = Systemd { place: self.place };
        let ran = enable && systemd.state(unit) == "active";
        match self.start(names, enable) {
            0 if ran => systemd.run(&["restart", unit], self.talk),
            code => code,
        }
    }

    fn say_spotify(&mut self, plan: &Plan<'_>, code: i32) {
        let login = format!("{}/spotify-token.json", self.place.live_state());
        let signed_out = matches!(files::read_private(&login), Ok(None));
        if code == 0 && signed_out && !plan.text("spotify", "client_id").is_empty() {
            self.talk.line(&said("spotify_next", &[]));
        }
    }

    /// Adds what this setup made to the record: units, the timer of updates if it is on, and the
    /// files of the installer. The folder for models is made if it is not there, and not recorded:
    /// nothing removes it.
    fn record(&mut self, plan: &Plan<'_>, names: &[&str]) -> Result<(), Stop> {
        let place = self.place;
        let mut made = Record {
            units: names.iter().map(|&name| name.to_owned()).collect(),
            ..Record::default()
        };
        let models = plan.values["data_dir"].as_str().unwrap_or_default();
        if !Path::new(models).exists() {
            fs::create_dir_all(models)?;
        }
        let timer = format!("{}/{TIMER}", place.unit_folder());
        if plan.is_on("update", "auto") && Path::new(&timer).is_file() {
            made.units.extend([TIMER.to_owned(), UPDATE.to_owned()]);
        }
        if plan.asked.from_installer {
            (made.venv, made.link) = self.installer_files()?;
        }
        if let Err(error) = record::add(place, made) {
            let why = trouble(&error, &record::file(place));
            self.talk.warn(&said("record_unwritten", &[("why", why)]));
        }
        Ok(())
    }

    /// The Python environment the installer made and the link to its `jarvisctl`, which is made if
    /// there is none. A file that is somebody else's stays, and that is said.
    fn installer_files(&mut self) -> io::Result<(Option<String>, Option<String>)> {
        let program = self.place.jarvisctl();
        let venv = program
            .strip_suffix("/bin/jarvisctl")
            .unwrap_or_default()
            .to_owned();
        if !venv.ends_with("/.venv") || !Path::new(&format!("{venv}/pyvenv.cfg")).is_file() {
            self.talk
                .say(&said("no_installer_files", &[("venv", venv)]));
            return Ok((None, None));
        }
        let link = record::link_file(self.place);
        let at = Path::new(&link);
        if fs::symlink_metadata(at).is_err() {
            fs::create_dir_all(at.parent().unwrap_or(at))?;
            symlink(&program, at)?;
        }
        if record::target(at) == Some(record::real_place(Path::new(&program))) {
            self.talk.say_of("command", &link);
            return Ok((Some(venv), Some(link)));
        }
        let about = [("link", link), ("command", program)];
        self.talk.say(&said("not_our_link", &about));
        Ok((Some(venv), None))
    }
}

/// The changes in the order of the settings, each with its value as it is read.
fn as_read(mut changes: Vec<Change>, values: &Map<String, Value>) -> Vec<Change> {
    let place = |way: &[&str]| {
        let section = values.keys().position(|name| name == way[0]);
        let keys = values[way[0]].as_object().into_iter().flat_map(Map::keys);
        (
            section,
            way.get(1)
                .map(|key| keys.clone().position(|name| name == key)),
        )
    };
    changes.sort_by_key(|(way, _)| place(way));
    for (way, value) in &mut changes {
        let mut read = &values[way[0]];
        for key in &way[1..] {
            read = &read[*key];
        }
        if !value.is_null() {
            *value = read.clone();
        }
    }
    changes
}

/// How large the speech model is that stays in memory (`audio.transcribe_pin`); 0 when none does.
fn pinned(plan: &Plan<'_>, place: &Place) -> u64 {
    if !plan.is_on("audio", "transcribe_pin") || !plan.text("audio", "speech_server").is_empty() {
        return 0;
    }
    let model = plan.text("audio", "transcribe_model");
    let engine = plan.text("audio", "transcribe_engine");
    let whisper = matches!(engine, "" | "whisper");
    let path = match model {
        "" => return 0,
        _ if !whisper && !FILE_ENGINES.contains(&engine) => return 0,
        path if path.starts_with('/') => path.to_owned(),
        // Voxtype keeps it under its name.
        name if whisper => format!("{}/voxtype/models/ggml-{name}.bin", place.data_home),
        _ => return 0,
    };
    fs::metadata(path).map_or(0, |found| found.len())
}

/// Whether a file holds certificates that can vouch for a server.
fn holds_certificates(path: &str) -> bool {
    let Ok(found) = CertificateDer::pem_file_iter(path) else {
        return false;
    };
    let mut trusted = RootCertStore::empty();
    for one in found {
        if !one.is_ok_and(|one| trusted.add(one).is_ok()) {
            return false;
        }
    }
    !trusted.is_empty()
}

/// What to run on the other computer: a tunnel to the server here, and a setup with its key.
fn client_command(strata: &Strata, place: &Place, target: Option<&str>) -> Result<String, Stop> {
    static HOST: LazyLock<Regex> = LazyLock::new(|| {
        let pattern = r"\A(?:[a-zA-Z0-9_][a-zA-Z0-9_.-]*@)?[a-zA-Z0-9][a-zA-Z0-9_.-]*\z";
        Regex::new(pattern).expect("a pattern that is tested")
    });
    if target.is_some_and(|target| !HOST.is_match(target)) {
        return Err(refused("ssh_target"));
    }
    let host = match strata.listen.contains(':') {
        true => format!("[{}]", strata.listen),
        false => strata.listen.clone(),
    };
    let show_key = quoted(&format!("cat -- {}", quoted(&strata.key_file(place))));
    let about = [
        ("host", host),
        ("port", strata.port.to_string()),
        ("target", target.unwrap_or("<ssh-target>").to_owned()),
        ("show_key", show_key),
    ];
    Ok(said("client_command", &about))
}

/// A word for a shell, which finds nothing in it to act on.
pub fn quoted(word: &str) -> String {
    let plain = |byte: u8| byte.is_ascii_alphanumeric() || b"@%+=:,./-_".contains(&byte);
    match !word.is_empty() && word.bytes().all(plain) {
        true => word.to_owned(),
        false => format!("'{}'", word.replace('\'', r#"'"'"'"#)),
    }
}
