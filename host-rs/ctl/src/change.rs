//! The settings commands with a value: `speed`, `voice`, `language`, `tools`, `pc-audio` and `wake`.
//!
//! What is asked for is checked in full before anything is saved, and what is not certain then is
//! left to Python. Once something was saved, nothing is: it would be done twice.

use std::{
    env,
    fs::File,
    io::{self, Read as _, Seek as _, Write as _},
    os::fd::{AsFd as _, OwnedFd},
    path::{Path, PathBuf},
    process::ExitCode,
    time::Duration,
};

use jarvis_contracts::TEXTS;
use jarvis_local::auditlog::{AuditLog, Rules};
use jarvis_program::pyjson;
use jarvis_services::{
    Place, general, holds,
    lifecycle::{Talk, restart_running_voice},
    saving::NotSaved,
    text_of, trouble,
};
use jarvis_settings::{
    definition::DEFINITION,
    folders::{Folders, expanded, real},
    languages::{self, Engine, name_of},
    voices,
    words::{quoted, strip},
    write::Change,
};
use jarvis_system::{folder, state::State};
use rustix::{
    fs::{MemfdFlags, memfd_create},
    stdio::{dup2_stderr, dup2_stdout},
};
use serde_json::{Map, Value, json};

use crate::{
    agent, control,
    door::Answer,
    forget::marked,
    journal::is_coloured,
    line::{Asked, LINE, filled},
    memory::kept_by,
    overview, plugins, private,
    shown::{self, said},
    status::Settings,
    tools::{self, Tool},
};

/// The version of the files that hold the mutes and the authority over what is heard on the PC.
const VERSION: u64 = 1;
/// How long the voice service may take to change its voice: it may have to load a model.
const SPEECH: Duration = Duration::from_secs(180);
const WAIT: Duration = Duration::from_secs(10);
/// What is heard on the PC, and what of several programs, in the words of the log.
const SPEAKERS: &str = TEXTS.at("pc_audio").at("speakers").words();
const MONITORED: &str = TEXTS.at("pc_audio").at("apps").words();
const SPEED: [&str; 2] = ["audio", "speech_speed"];
const VOICE: [&str; 2] = ["audio", "voice"];
const HEARD: [&str; 2] = ["audio", "transcribe_languages"];

pub type Values = Map<String, Value>;

/// Does it, or leaves it to Python before anything is said.
pub fn answer(asked: &Asked, agent: bool, settings: &Settings, place: &Place) -> Option<Answer> {
    let Settings { values, notes } = settings;
    let call = Call::new(asked, agent, notes, place)?;
    match asked.command {
        "speed" => speed(call, asked.value("value")?),
        "voice" => voice(call, asked.value("name")?, &values["audio"]),
        "language" => {
            let (action, code) = (asked.value("action")?, asked.value("code"));
            language(call, action == "add", code, &values["audio"])
        }
        "pc-audio" => pc_audio(call, asked),
        "wake" => wake(call, asked),
        "plugins" => plugins::answer(call, asked, values),
        _ => None,
    }
}

/// One command that changes something.
pub struct Call {
    command: &'static str,
    pub place: Place,
    /// Whether the answer is one line of JSON.
    pub agent: bool,
    /// What an agent is told at the end.
    lines: Vec<String>,
    errors: Vec<String>,
    /// What else an agent is told when all went well.
    pub fields: Values,
    /// Whether something could not be written to the user.
    unheard: bool,
}

impl Talk for Call {
    fn line(&mut self, line: &str) {
        if self.agent {
            self.lines.push(line.to_owned());
        } else {
            self.unheard |= writeln!(io::stdout(), "{line}").is_err();
        }
    }

    fn warn(&mut self, line: &str) {
        let line = said("error", &[("why", line)]);
        self.trouble(&line);
    }

    fn trouble(&mut self, text: &str) {
        if self.agent {
            self.errors.push(text.to_owned());
        } else {
            let _ = writeln!(io::stderr(), "{text}");
        }
    }

    fn check(&mut self, what: &str, failed: Option<&str>) {
        let line = match failed {
            None => format!("{} {what}", self.marked("ok", "32")),
            Some(why) => format!("{} {what}  -> {why}", self.marked("FAIL", "1;31")),
        };
        self.line(&line);
    }

    fn note(&mut self, line: &str) {
        let line = format!("{} {line}", self.marked("note", "36"));
        self.line(&line);
    }
}

impl Call {
    /// `notes` are what is said of the settings.
    pub fn new(asked: &Asked, agent: bool, notes: &[String], place: &Place) -> Option<Self> {
        Some(Self {
            command: LINE.command_name(asked.command)?,
            place: place.clone(),
            agent,
            // People read them before the answer.
            errors: if agent { notes.to_vec() } else { Vec::new() },
            lines: Vec::new(),
            fields: Map::new(),
            unheard: false,
        })
    }

    /// The word that a line begins with, in colour on a terminal.
    fn marked(&self, word: &str, colour: &str) -> String {
        marked(word, colour, !self.agent && is_coloured())
    }

    /// The answer that `work` gives, which returns the exit code.
    pub fn goes(mut self, work: impl FnOnce(&mut Self) -> u8 + 'static) -> Answer {
        Answer::Goes(Box::new(move || {
            let code = work(&mut self);
            self.close(code)
        }))
    }

    /// Ends a command that did nothing, because of what is wrong with it.
    pub fn refused(self, why: String) -> Answer {
        self.goes(move |call| {
            call.warn(&why);
            2
        })
    }

    fn close(mut self, code: u8) -> ExitCode {
        if self.agent {
            let said = match self.command {
                "model" | "pc-audio" | "wake" | "start" | "stop" | "restart" | "setup"
                | "update" => {
                    agent::lines(self.command, &self.lines.join("\n"), &self.errors, code)
                }
                name => {
                    // What an uninstall did counts most when some of it failed.
                    let fields = if code == 0 || name == "uninstall" {
                        self.fields
                    } else {
                        Map::new()
                    };
                    agent::told(name, fields, &self.errors, code)
                }
            };
            self.unheard = io::stdout().write_all(said.as_bytes()).is_err();
        }
        match self.unheard {
            true => ExitCode::FAILURE,
            false => ExitCode::from(code),
        }
    }

    /// Saves settings and returns them all as they are then, or the exit code after it said why
    /// not.
    fn save(&mut self, changes: &[Change<'_>]) -> Result<Values, u8> {
        self.save_what(|_| Ok(Some(changes.to_vec())))
    }

    pub fn save_what<'a>(
        &mut self,
        changes: impl FnOnce(&Values) -> Result<Option<Vec<Change<'a>>>, NotSaved>,
    ) -> Result<Values, u8> {
        let file = self.place.settings_file();
        self.place.save_what(changes).map_err(|why| match why {
            NotSaved::Refused(why) => {
                self.warn(&why.0);
                2
            }
            NotSaved::File(why) if why.kind() == io::ErrorKind::TimedOut => {
                let seconds = pyjson::repr(self.place.save_wait.as_secs_f64());
                self.trouble(&said(
                    "save_waits",
                    &[("file", &file), ("seconds", &seconds)],
                ));
                1
            }
            NotSaved::File(why) => {
                self.warn(&said("not_saved", &[("why", &trouble(&why, &file))]));
                1
            }
        })
    }

    /// Writes down that a setting changed. Returns whether it could.
    pub fn audit(&mut self, values: &Values, event: &Value) -> bool {
        let noted = self.log(values).record(event);
        if let Err(why) = &noted {
            self.not_noted(&why.to_string());
        }
        noted.is_ok()
    }

    /// The audit log, kept as the settings say.
    pub fn log(&self, values: &Values) -> Log {
        // The user's own folder may be reached by a link, as when it lies on another drive.
        let state = Path::new(&self.place.state);
        Log {
            state: state.canonicalize().unwrap_or_else(|_| state.to_owned()),
            rules: kept_by(values).unwrap_or_default(),
        }
    }

    /// Says that something was done and not written down.
    pub fn not_noted(&mut self, why: &str) {
        self.warn(&said("not_audited", &[("why", why)]));
    }

    /// Gives an agent one more field, which it gets when the command did its work.
    pub fn field(&mut self, name: &str, value: Value) {
        self.fields.insert(name.to_owned(), value);
    }

    /// Has the running voice service take what was saved. One that is off takes it when it starts.
    fn apply(&mut self, word: &str, setting: &str, wait: Duration) -> bool {
        let Some(reply) = control::send(word, wait) else {
            return true;
        };
        let taken = reply.get("ok") == Some(&true.into());
        if !taken {
            let why = text_of(reply.get("error").unwrap_or(&Value::Null));
            let setting = said(setting, &[]);
            self.warn(&said(
                "not_applied",
                &[("setting", &setting), ("why", &why)],
            ));
        }
        taken
    }

    /// Restarts the voice service if it runs, and never starts the model.
    pub fn restart(&mut self) -> bool {
        let place = self.place.clone();
        self.apart(|call| restart_running_voice(&place, call, true))
    }

    /// Does work that starts programs. What they print must not stand beside the one line for an agent.
    pub fn apart<T>(&mut self, work: impl FnOnce(&mut Self) -> T) -> T {
        if !self.agent {
            return work(self);
        }
        let kept = Kept::begin();
        let done = work(self);
        let [out, err] = kept.map(Kept::end).unwrap_or_default();
        let lines = |said: &str| -> Vec<String> {
            let lines = said.split(agent::BREAKS).map(str::to_owned);
            lines.filter(|line| !strip(line).is_empty()).collect()
        };
        self.lines.extend(lines(&out));
        self.errors.extend(lines(&err));
        done
    }
}

/// Where the events of a command are written down.
pub struct Log {
    state: PathBuf,
    rules: Rules,
}

impl Log {
    pub fn record(&self, event: &Value) -> io::Result<()> {
        let (state, rules) = (&*self.state, self.rules);
        AuditLog { state, rules }.record(event)
    }
}

/// What this process and the programs it starts print, kept from the user until its end.
struct Kept {
    files: [File; 2],
    before: [OwnedFd; 2],
}

impl Kept {
    fn begin() -> Option<Self> {
        let file = || Some(File::from(memfd_create("said", MemfdFlags::CLOEXEC).ok()?));
        let files = [file()?, file()?];
        let before = [
            io::stdout().as_fd().try_clone_to_owned().ok()?,
            io::stderr().as_fd().try_clone_to_owned().ok()?,
        ];
        let kept = Self { files, before };
        let begun = dup2_stdout(&kept.files[0]).and_then(|()| dup2_stderr(&kept.files[1]));
        if begun.is_err() {
            kept.end(); // or the answer itself would be kept, too
            return None;
        }
        Some(kept)
    }

    /// Lets the user hear again, and returns what was kept.
    fn end(self) -> [String; 2] {
        let _ = dup2_stdout(&self.before[0]);
        let _ = dup2_stderr(&self.before[1]);
        self.files.map(|mut file| {
            let mut said = Vec::new();
            let _ = file.rewind().and_then(|()| file.read_to_end(&mut said));
            String::from_utf8_lossy(&said).into_owned()
        })
    }
}

fn speed(call: Call, given: &str) -> Option<Answer> {
    // Python reads more kinds of numbers, and says what is wrong with others.
    let is_plain = given.bytes().all(|one| one.is_ascii_digit() || one == b'.');
    let speed: f64 = given.parse().ok().filter(|_| is_plain)?;
    let limits = &DEFINITION.settings.at("audio.speech_speed")?.limits;
    if speed < limits.min? || speed > limits.max? {
        return None;
    }
    let usual = DEFINITION
        .settings
        .at("audio.speech_speed")?
        .default
        .clone()?;
    call.place.planned(&[(&SPEED, speed.into())]).ok()?;
    Some(call.goes(move |call| {
        if let Err(code) = call.save(&[(&SPEED, speed.into())]) {
            return code;
        }
        call.line(&said("speed", &[("speed", &general(speed, 6))]));
        call.fields.insert("speech_speed".into(), speed.into());
        call.fields.insert("default".into(), usual);
        u8::from(!call.apply("reload_speech", "speech_changed", SPEECH))
    }))
}

fn voice(call: Call, name: &str, audio: &Value) -> Option<Answer> {
    // Python makes other letters small, and reads other digits, in a way of its own.
    if !name.is_ascii() {
        return None;
    }
    let Some(chosen) = voices::find(name, audio) else {
        let name = quoted(name);
        return Some(call.refused(said("voice_unknown", &[("name", &name)])));
    };
    let setting = chosen.setting();
    let planned = call.place.planned(&[(&VOICE, setting.clone().into())]);
    let planned = shown::voice_fields(&planned.ok()?["audio"])?;
    Some(call.goes(move |call| {
        let values = match call.save(&[(&VOICE, setting.into())]) {
            Ok(values) => values,
            Err(code) => return code,
        };
        let about = [("name", &*chosen.choice()), ("summary", &chosen.summary())];
        call.line(&said("voice_chosen", &about));
        call.fields = shown::voice_fields(&values["audio"]).unwrap_or(planned);
        u8::from(!call.apply("reload_speech", "speech_changed", SPEECH))
    }))
}

fn language(call: Call, adds: bool, code: Option<&str>, audio: &Value) -> Option<Answer> {
    let action = if adds { "add" } else { "remove" };
    let Some(code) = code.filter(|code| !code.is_empty()) else {
        return Some(call.refused(said("language_which", &[("action", action)])));
    };
    // Python makes other letters small in a way of its own.
    if !code.is_ascii() {
        return None;
    }
    let code = languages::heard_code(code);
    let engine = Engine::of(audio)?;
    let after = move |audio: &Value, engine: &Engine, code: &str| {
        let heard = shown::heard(audio);
        match adds {
            true => languages::added(&heard, code, engine),
            false => languages::removed(&heard, code),
        }
    };
    let heard = match after(audio, &engine, &code) {
        Err(why) => return Some(call.refused(why)),
        Ok(heard) => heard,
    };
    let mut changed = heard != shown::heard(audio);
    if changed {
        call.place.planned(&[(&HEARD, heard.into())]).ok()?;
    }
    let mut audio = audio.clone();
    Some(call.goes(move |call| {
        let mut noted = true;
        if changed {
            let mut was = Vec::new();
            // What another command added meanwhile stays.
            let saved = call.save_what(|now| {
                was = shown::heard(&now["audio"]);
                let heard = after(&now["audio"], &engine, &code);
                let heard =
                    heard.map_err(|why| NotSaved::Refused(jarvis_services::Refused(why)))?;
                Ok((heard != was).then(|| vec![(&HEARD[..], heard.into())]))
            });
            let mut values = match saved {
                Ok(values) => values,
                Err(code) => return code,
            };
            let to = shown::heard(&values["audio"]);
            changed = to != was;
            if changed {
                let event = json!({
                    "event": "setting_changed",
                    "setting": HEARD.join("."),
                    "was": was,
                    "to": to,
                    "source": "cli",
                });
                noted = call.audit(&values, &event);
            }
            audio = values["audio"].take();
        }
        call.fields = shown::language_fields(&audio, &engine);
        call.fields.insert("changed".into(), changed.into());
        for line in language_lines(action, &code, &audio, changed) {
            call.line(&line);
        }
        u8::from(!(!changed || call.restart()) || !noted)
    }))
}

/// What came of adding a language, or taking one away.
fn language_lines(action: &str, code: &str, audio: &Value, changed: bool) -> [String; 2] {
    let heard = shown::heard(audio).join(", ");
    let about = [("name", name_of(code)), ("code", code), ("heard", &heard)];
    let same = if changed { "" } else { "_same" };
    let spoken = languages::spoken(audio);
    let mut spoken = spoken.iter();
    let spoken = spoken.find(|(one, _)| one.split('-').next() == Some(code));
    [
        said(&format!("language_{action}{same}"), &about),
        match spoken {
            Some((_, name)) => said("language_voice", &[("name", name)]),
            None => said("language_no_voice", &about),
        },
    ]
}

/// Says that it lacks what the tool is to be set to.
pub fn tool_how(call: Call) -> Answer {
    call.goes(|call| {
        call.trouble(&said("tool_how", &[]));
        2
    })
}

/// Switches one of the tools `all` on or off. `values` are the settings.
pub fn tool(
    call: Call,
    name: &str,
    setting: &str,
    all: Vec<Tool>,
    values: &Values,
) -> Option<Answer> {
    let Some(mut tool) = all.into_iter().find(|tool| tool.name == name) else {
        let name = quoted(name);
        return Some(call.refused(said("tool_unknown", &[("name", &name)])));
    };
    let name = jarvis_operations::names().find(|one| *one == name)?;
    let way = ["boundaries", "classes", name];
    tool.is_on = setting != "off";
    let (is_on, to) = (tool.is_on, tools::class(tool.is_on));
    // Every tool ships switched on, and what is as it ships is no entry.
    let new = move || if is_on { Value::Null } else { to.into() };
    if call.place.planned(&[(&way, new())]).ok()?.is_empty() || kept_by(values).is_none() {
        return None;
    }
    Some(call.goes(move |call| {
        let mut was = to;
        let saved = call.save_what(|now| {
            was = tools::class(tools::is_on(now, name));
            Ok(Some(vec![(&way[..], new())]))
        });
        let values = match saved {
            Ok(values) => values,
            Err(code) => return code,
        };
        let event = json!({
            "event": "tool_class_changed", "op": name, "was": was, "to": to, "source": "cli",
        });
        let noted = call.audit(&values, &event);
        let restarted = call.restart();
        let label = tools::label(is_on);
        call.line(&said("tool_set", &[("name", name), ("label", label)]));
        call.fields.insert("tool".into(), tool.told());
        u8::from(!(restarted && noted))
    }))
}

/// The names in a list with commas. `None` when one is empty, which Python explains.
fn listed(names: &str) -> Option<Vec<String>> {
    let names = names.split(',').map(|name| strip(name).to_owned());
    let names: Vec<_> = names.collect();
    names.iter().all(|name| !name.is_empty()).then_some(names)
}

fn pc_audio(call: Call, asked: &Asked) -> Option<Answer> {
    let state = asked.value("state").map(|state| state == "on");
    let authority = asked
        .value("--authority")
        .map(|authority| authority == "on");
    let named = match asked.value("--apps").map(listed) {
        Some(apps) => Some(apps?),
        None => asked.has("--all-output").then(Vec::new),
    };
    let restarts = named.is_some() || authority.is_some();
    let mut changes: Vec<Change<'static>> = Vec::new();
    changes.extend(state.map(|on| (&["audio", "listen_to_pc"][..], on.into())));
    changes.extend(named.map(|apps| (&["audio", "pc_audio_apps"][..], apps.into())));
    let planned = call.place.planned(&changes).ok()?;
    let folder = Path::new(&call.place.state).to_owned();
    // Python knows what to do about a file that is not as Jarvis writes it.
    overview::audio(&planned["audio"], &folder)?;
    if state == Some(true) {
        muted(&folder)?;
    }
    kept_by(&planned)?;
    // Python makes other letters small in a way of its own.
    if authority.is_some() && !apps(&planned["audio"]).all(str::is_ascii) {
        return None;
    }
    Some(call.goes(move |call| {
        let mut values = planned;
        if !changes.is_empty() {
            values = match call.save(&changes) {
                Ok(values) => values,
                Err(code) => return code,
            };
        }
        if state == Some(true)
            && let Err(why) = unmute(&folder)
        {
            call.warn(&said("mute_stays", &[("why", &why)]));
            return 1;
        }
        let audio = &values["audio"];
        let mut noted = true;
        if let Some(granted) = authority {
            if let Err(why) = save_authority(audio, &folder, granted) {
                call.warn(&said("authority_not_saved", &[("why", &why)]));
                return 1;
            }
            let event = json!({
                "event": "pc_audio_authority",
                "granted": granted,
                "source": source(audio),
                "via": "cli",
            });
            noted = call.audit(&values, &event);
        }
        if let Some(summary) = overview::audio(audio, &folder) {
            call.line(&overview::said("pc_audio", &[("summary", &summary)]));
        }
        let taken = match restarts {
            true => call.restart(),
            false => call.apply("reload_pc_audio", "pc_audio_changed", WAIT),
        };
        u8::from(!(taken && noted))
    }))
}

/// The programs that are listened to.
fn apps(audio: &Value) -> impl Iterator<Item = &str> {
    let apps = audio["pc_audio_apps"].as_array().into_iter().flatten();
    apps.filter_map(Value::as_str).map(strip)
}

/// What is heard on the PC, in the words of its log.
fn source(audio: &Value) -> String {
    let apps: Vec<_> = apps(audio).filter(|app| !app.is_empty()).collect();
    match apps[..] {
        [] => SPEAKERS.to_owned(),
        [app] => app.to_owned(),
        _ => filled(MONITORED, &[("apps", &apps.join(", "))]),
    }
}

/// Keeps whether whoever is heard there may use the tools, for these programs.
fn save_authority(audio: &Value, folder: &Path, granted: bool) -> Result<(), String> {
    let mut apps: Vec<_> = apps(audio).map(str::to_lowercase).collect();
    apps.sort_unstable();
    apps.dedup();
    let path = folder.join("pc-audio-authority.json");
    let state = json!({"apps": apps, "granted": granted, "version": VERSION});
    keep(&path, &state)
}

/// Writes a private file in the state folder.
fn keep(path: &Path, state: &Value) -> Result<(), String> {
    let file = State {
        path,
        version: VERSION,
    };
    let made = path
        .parent()
        .map_or(Ok(()), |folder| folder::make(folder).map(drop));
    let written = made.and_then(|()| file.write(state));
    written.map_err(|why| trouble(&why, &path.to_string_lossy()))
}

/// Which inputs the user muted, the microphone and the PC. `None` for a file that is not as Jarvis
/// writes it.
fn muted(folder: &Path) -> Option<[bool; 2]> {
    let Some(text) = private::text(&folder.join("mutes.json"), private::SHORT)? else {
        return Some([false; 2]);
    };
    let saved: Values = serde_json::from_str(&text).ok()?;
    let is_ours = saved.get("version").and_then(Value::as_u64) == Some(VERSION);
    is_ours.then(|| ["mic", "pc"].map(|input| saved.get(input) == Some(&true.into())))
}

/// Lifts the mute of the PC in the running service, or in what it keeps while none runs.
fn unmute(folder: &Path) -> Result<(), String> {
    match control::send("unmute_pc", WAIT) {
        Some(reply) if reply.get("ok") == Some(&true.into()) => Ok(()),
        Some(reply) => {
            let why = reply.get("error").filter(|why| holds(why));
            Err(why.map_or_else(|| said("mute_refused", &[]), text_of))
        }
        None => match muted(folder) {
            Some([mic, true]) => {
                let state = json!({"mic": mic, "pc": false, "version": VERSION});
                keep(&folder.join("mutes.json"), &state)
            }
            _ => Ok(()),
        },
    }
}

fn wake(call: Call, asked: &Asked) -> Option<Answer> {
    let mut changes: Vec<Change<'static>> = Vec::new();
    if let Some(engine) = asked.value("engine") {
        changes.push((&["audio", "wake_engine"], engine.into()));
    }
    if let Some(model) = asked.value("--model") {
        let home = Folders::of_user()?.home;
        let model = expanded(Some(model).filter(|model| !model.is_empty())?, &home)?;
        let model = real(&env::current_dir().ok()?.join(model));
        changes.push((&["audio", "azure_keyword_model"], model.to_str()?.into()));
    }
    if let Some(words) = asked.value("--words") {
        let suffix = &LINE.shown.wake_suffix;
        let words: Option<Vec<_>> = words
            .split(',')
            .map(|name| {
                let name = strip(name);
                let name = name.strip_suffix(suffix.as_str()).unwrap_or(name);
                (!name.is_empty()).then(|| name.to_owned())
            })
            .collect();
        changes.push((&["audio", "wake_words"], words?.into()));
    }
    // Python says what is wrong with a value.
    let planned = call.place.planned(&changes).ok()?;
    let listed = |values: &Values| {
        let data = values["data_dir"].as_str()?;
        shown::wake(&values["audio"], Path::new(data))
    };
    let before = listed(&planned)?;
    Some(call.goes(move |call| {
        let values = match call.save(&changes) {
            Ok(values) => values,
            Err(code) => return code,
        };
        for line in listed(&values).unwrap_or(before) {
            call.line(&line);
        }
        let audio = &values["audio"];
        let model = audio["azure_keyword_model"].as_str().unwrap_or_default();
        if audio["wake_engine"] == "azure" && !Path::new(model).is_file() {
            call.line(&said("azure_no_file", &[]));
        }
        u8::from(!call.restart())
    }))
}
