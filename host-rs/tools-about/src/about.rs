//! How Jarvis is set up, as `about_jarvis` tells it: plain words first, then the details to give if asked.

use std::{
    collections::BTreeMap,
    fs,
    os::unix::fs::PermissionsExt as _,
    path::{Path, PathBuf},
};

use jarvis_services::{Mode, Role, Strata, general, read_run_config, reads_pictures, workspace};
use jarvis_settings::{voices, words::strip};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Map, Value};

use crate::{files::Files, told::say};

/// All that Jarvis tells of itself in Jarvis Web, to its owner as to everybody else: what the page's
/// Diagnostics shows. Neither the model nor what serves it may be a field here.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Web {
    pub name: String,
    pub version: String,
    /// The tokens of the context window.
    pub context: u64,
}

impl Web {
    pub fn said(&self) -> String {
        let context = self.context.to_string();
        let about = [
            ("name", &*self.name),
            ("version", &self.version),
            ("context", &context),
        ];
        say("web", &about)
    }
}

/// What the user of this computer is told from.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Here {
    pub version: String,
    /// `live` or `sandbox`.
    pub profile: String,
    /// `voice` or `chat`.
    pub channel: String,
    /// The settings as Jarvis goes by them now, by section; under `files` those of the profile in use.
    pub settings: Map<String, Value>,
    pub limits: Limits,
    pub files: Files,
    /// The folder of what Jarvis keeps, which is never read.
    pub state: PathBuf,
    /// The transcript of this session, if it has one.
    pub session: Option<PathBuf>,
    /// The model that answers, when it is not told from the settings.
    pub model: Option<String>,
    pub t3: T3Place,
}

/// How much one request may do.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Limits {
    pub steps: u64,
    pub calls: u64,
    pub reply: u64,
    /// The tokens of the conversation that are remembered, or what the window leaves.
    pub memory: Option<u64>,
    pub detail: Detail,
}

#[derive(Clone, Copy, Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Detail {
    Condensed,
    Full,
}

/// Where T3 Code would be.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct T3Place {
    /// Its folder.
    pub home: PathBuf,
    /// Where programs are looked for, as in `PATH`.
    pub search: String,
}

#[derive(Deserialize)]
struct Persona {
    name: String,
    personality: String,
    traits: Vec<String>,
    address: String,
    tone: String,
}

#[derive(Deserialize)]
struct Audio {
    voice: String,
    speech_speed: f64,
    speech_server: String,
    transcribe_model: String,
    transcribe_engine: String,
    wake_engine: String,
    wake_words: Vec<String>,
    azure_keyword_model: String,
    follow_up_s: f64,
    barge_in: bool,
    listen_when_locked: bool,
    listen_to_pc: bool,
}

#[derive(Deserialize)]
struct Boundaries {
    classes: BTreeMap<String, String>,
    max_actions: u64,
    actions_window_s: f64,
}

#[derive(Deserialize)]
struct Shell {
    enabled: bool,
}

#[derive(Deserialize)]
struct Folders {
    read_roots: Vec<String>,
    write_roots: Vec<String>,
    workspace: String,
}

#[derive(Deserialize)]
struct Acp {
    t3_command: String,
    push_to_t3: bool,
}

#[derive(Deserialize)]
struct Privacy {
    transcripts: bool,
    keep_days: u64,
}

fn yes(value: bool) -> String {
    say(if value { "on" } else { "off" }, &[])
}

fn seconds(count: f64) -> String {
    let name = if count == 1.0 { "second" } else { "seconds" };
    say(name, &[("count", &general(count, 6))])
}

/// The names in a row, or the word for none.
fn listed(names: &[String], none: &str) -> String {
    if names.is_empty() {
        say(none, &[])
    } else {
        names.join(", ")
    }
}

impl Persona {
    fn line(&self) -> String {
        let none = say("no_personality", &[]);
        let personality = Some(&self.personality).filter(|personality| !personality.is_empty());
        let personality = personality.unwrap_or(&none);
        let mut line = say("personality", &[("personality", personality)]);
        let mut traits = self.traits.clone();
        // The setting that was before the traits is read as one more of them.
        traits.extend(Some(strip(&self.tone).trim_end_matches('.').to_owned()));
        traits.pop_if(|tone| tone.is_empty());
        if !traits.is_empty() {
            line += &say("traits", &[("traits", &traits.join("; "))]);
        }
        if !self.address.is_empty() {
            line += &say("address", &[("address", &self.address)]);
        }
        line
    }
}

impl Audio {
    fn heard(&self) -> String {
        let here = self.speech_server.is_empty();
        say(if here { "speech_here" } else { "speech_server" }, &[])
    }

    fn heard_with(&self) -> Option<String> {
        let engine = match &*self.transcribe_engine {
            "" => String::new(),
            engine => say("speech_engine", &[("engine", engine)]),
        };
        let about = [("model", &*self.transcribe_model), ("engine", &engine)];
        self.speech_server
            .is_empty()
            .then(|| say("speech_model", &about))
    }

    /// The voice by its plain name, or as it is set when nobody knows it. `all` is `[audio]`.
    fn spoken(&self, all: &Value) -> String {
        let found = voices::find(&self.voice, all).map(|voice| voice.name());
        let speed = if self.speech_speed == 1.0 {
            say("speed_normal", &[])
        } else {
            say("speed", &[("speed", &general(self.speech_speed, 6))])
        };
        let voice = found.as_deref().unwrap_or(&self.voice);
        say("voice", &[("voice", voice), ("speed", &speed)])
    }

    /// What wakes Jarvis in plain words, and its model for the details.
    fn wake(&self) -> (String, String) {
        if self.wake_engine == "azure" {
            let none = say("not_set", &[]);
            let model = Some(&self.azure_keyword_model).filter(|model| !model.is_empty());
            let about = [("model", &**model.unwrap_or(&none))];
            return (say("wake_azure", &[]), say("wake_azure_model", &about));
        }
        let models = self.wake_words.join(", ");
        let model = say("wake_models", &[("models", &models)]);
        (models.replace('_', " "), model)
    }

    fn woken(&self, wake: &str) -> String {
        let about = [
            ("wake", wake),
            ("follow_up", &seconds(self.follow_up_s)),
            ("barge_in", &yes(self.barge_in)),
            ("locked", &yes(self.listen_when_locked)),
            ("pc_audio", &yes(self.listen_to_pc)),
        ];
        say("wake", &about)
    }
}

impl Boundaries {
    fn line(&self) -> String {
        let overrides = self.classes.iter();
        let overrides: Vec<_> = overrides
            .map(|(op, class)| format!("{op} {class}"))
            .collect();
        let window = seconds(self.actions_window_s.round_ties_even());
        let about = [
            ("overrides", &*listed(&overrides, "none")),
            ("most", &self.max_actions.to_string()),
            ("window", &window),
        ];
        say("boundaries", &about)
    }
}

impl Limits {
    fn line(&self) -> String {
        let memory = self.memory.map_or_else(
            || say("memory_window", &[]),
            |tokens| say("memory", &[("tokens", &tokens.to_string())]),
        );
        let detail = match self.detail {
            Detail::Condensed => "memory_condensed",
            Detail::Full => "memory_full",
        };
        let about = [
            ("steps", &*self.steps.to_string()),
            ("calls", &self.calls.to_string()),
            ("reply", &self.reply.to_string()),
            ("memory", &memory),
            ("detail", &say(detail, &[])),
        ];
        say("limits", &about)
    }
}

impl Privacy {
    /// What is kept of each session (ADR 0036).
    fn line(&self) -> String {
        let kept = if self.transcripts {
            let how_long = match self.keep_days {
                0 => say("sessions_always", &[]),
                days => say("sessions_days", &[("days", &days.to_string())]),
            };
            say("sessions_kept", &[("how_long", &how_long)])
        } else {
            say("sessions_off", &[])
        };
        say("sessions", &[("kept", &kept)])
    }
}

/// Whether a program is there to run. None is started.
fn runs(command: &str, search: &str) -> bool {
    let is_there = |path: &Path| {
        let found = fs::metadata(path);
        found.is_ok_and(|found| !found.is_dir() && found.permissions().mode() & 0o111 != 0)
    };
    if command.contains('/') {
        return is_there(Path::new(command));
    }
    let mut folders = search.split(':').filter(|folder| !folder.is_empty());
    !command.is_empty() && folders.any(|folder| is_there(&Path::new(folder).join(command)))
}

impl Acp {
    /// Whether T3 Code is on this computer and what is sent to it, and how to have it.
    fn lines(&self, place: &T3Place) -> [String; 2] {
        let there = runs(&self.t3_command, &place.search);
        let pushing = yes(self.push_to_t3);
        let pushing = [("pushing", &*pushing)];
        if !there && !place.home.is_dir() {
            let cannot = if self.push_to_t3 {
                say("t3_none_pushing", &[])
            } else {
                String::new()
            };
            let plain = say("t3_none", &[("pushing", &cannot)]);
            return [plain, say("t3_none_detail", &pushing)];
        }
        let state = match (self.push_to_t3, there) {
            (true, true) => "t3_pushing",
            (true, false) => "t3_cannot",
            (false, true) => "t3_not_pushing",
            (false, false) => "t3_would_fail",
        };
        let plain = say("t3", &[("state", &say(state, &[]))]);
        [plain, say("t3_detail", &pushing)]
    }
}

impl Here {
    fn section<T: DeserializeOwned>(&self, name: &str) -> Option<T> {
        T::deserialize(self.settings.get(name)?).ok()
    }

    /// The model in plain words, and what only a question about the setup needs.
    fn model(&self, strata: &Strata) -> (String, Vec<String>) {
        if let Some(model) = &self.model {
            return (say("model_reported", &[("model", model)]), Vec::new());
        }
        let sees = |place: &str, sees: bool| {
            let no = if sees { "" } else { "no_" };
            say(&format!("{no}pictures_{place}"), &[])
        };
        let context = strata.context.to_string();
        if strata.mode == Role::Remote {
            let pictures = sees("remote", strata.remote_pictures);
            let about = [("model", &*strata.far_model), ("pictures", &pictures)];
            let detail = say("context_remote", &[("context", &context)]);
            return (say("model_remote", &about), vec![detail]);
        }
        let run = match read_run_config(strata) {
            Ok(run) => run,
            Err(why) => {
                let why = say("model_why", &[("why", &why.0)]);
                return (say("model_none", &[]), vec![why]);
            }
        };
        let or = |found: String, none: &str| match found.is_empty() {
            true => say(none, &[]),
            false => found,
        };
        let pictures = sees("local", reads_pictures(strata));
        let name = or(run.name(), "unnamed");
        let file = run.model().unwrap_or_default();
        let file = Path::new(&file).file_name().unwrap_or_default();
        let exe = run.data.get("exe").and_then(Value::as_str);
        let exe = exe.unwrap_or_default();
        let engine = exe.strip_prefix("component:").unwrap_or(exe);
        #[expect(clippy::cast_precision_loss, reason = "a time in seconds")]
        let idle = seconds(strata.idle_unload_s as f64);
        let about = [
            ("file", &*or(file.to_string_lossy().into(), "not_named")),
            ("engine", &or(engine.to_owned(), "unknown_engine")),
            ("port", &strata.port.to_string()),
            ("context", &context),
            ("idle", &idle),
        ];
        let details = vec![
            say("model_file", &about),
            say("run_config", &[("path", &run.path)]),
        ];
        let about = [("model", &*name), ("pictures", &pictures)];
        (say("model_local", &about), details)
    }

    /// Whether the workspace is in use. One that is missing is not made.
    fn workspace(&self, folders: &Folders) -> String {
        let folder = workspace::folder(&self.settings, &self.files.boundary.home);
        let about = [("folder", &*folders.workspace)];
        match workspace::trouble(Path::new(&folder), false) {
            Some(problem) => say("workspace_no", &[about[0], ("problem", &problem)]),
            None => say("workspace", &about),
        }
    }

    /// `None` when a setting is not as this program knows it: Python tells it then.
    pub fn said(&self) -> Option<String> {
        let persona: Persona = self.section("persona")?;
        let audio: Audio = self.section("audio")?;
        let boundaries: Boundaries = self.section("boundaries")?;
        let shell: Shell = self.section("shell")?;
        let folders: Folders = self.section("files")?;
        let acp: Acp = self.section("acp")?;
        let privacy: Privacy = self.section("privacy")?;
        let data = self.settings.get("data_dir")?.as_str()?;
        let strata = Strata::read(&self.settings, Mode::Normal)?;

        let is_far = strata.mode == Role::Remote;
        let place = if is_far {
            "where_remote"
        } else {
            "where_local"
        };
        let replies = match &*self.channel {
            "voice" => "spoken",
            _ => "written",
        };
        let (model, model_details) = self.model(&strata);
        let (wake, wake_model) = audio.wake();
        let [t3, t3_detail] = acp.lines(&self.t3);
        let program = [
            ("name", &*persona.name),
            ("version", &self.version),
            ("where", &say(place, &[])),
            ("profile", &self.profile),
        ];
        let conversation = [("channel", &*self.channel), ("replies", &say(replies, &[]))];
        let mut lines = vec![
            say("program", &program),
            persona.line(),
            say("conversation", &conversation),
            model,
            audio.heard(),
            audio.spoken(&self.settings["audio"]),
            audio.woken(&wake),
            boundaries.line(),
            say("files_plain", &[("shell", &yes(shell.enabled))]),
            self.limits.line(),
            privacy.line(),
            t3,
            say("asked", &[]),
            say("details", &[]),
            say("licence", &[]),
        ];
        lines.extend(model_details);
        lines.extend(audio.heard_with());
        lines.push(wake_model);
        let about = [
            ("read", &*listed(&folders.read_roots, "nowhere")),
            ("written", &listed(&folders.write_roots, "nowhere")),
            ("workspace", &self.workspace(&folders)),
        ];
        lines.push(say("files", &about));
        let config = self.files.config.join("config.toml");
        let about = [
            ("config", &*config.to_string_lossy()),
            ("state", &self.state.to_string_lossy()),
            ("data", data),
        ];
        lines.push(say("places", &about));
        lines.push(t3_detail);
        if let Some(session) = self.session.as_ref().filter(|_| privacy.transcripts) {
            let folder = self.state.join("transcripts");
            let about = [
                ("folder", &*folder.to_string_lossy()),
                ("file", &session.to_string_lossy()),
            ];
            lines.push(say("transcripts", &about));
        }
        let names = self.files.readable().join(", ");
        lines.push(say("readable", &[("names", &names)]));
        Some(lines.join("\n"))
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn the_web_is_told_what_diagnostics_shows_and_nothing_else() {
        let asked = json!({"name": "Jarvis", "version": "1.2", "context": 4096});
        let said = Web::deserialize(&asked).unwrap().said();
        for part in [
            "Name: Jarvis.",
            "Version: 1.2.",
            "Context window: 4096 tokens.",
        ] {
            assert!(said.contains(part), "{said}");
        }
        let mut more = asked;
        more["model"] = "some-model".into();
        assert!(Web::deserialize(&more).is_err());
    }

    #[test]
    fn a_program_is_looked_for_as_a_shell_does() {
        let home = tempfile::tempdir().unwrap();
        let path = home.path().join("t3");
        let search = format!("/nonexistent:{}", home.path().display());
        fs::write(&path, "").unwrap();
        assert!(!runs("t3", &search));
        fs::set_permissions(&path, fs::Permissions::from_mode(0o755)).unwrap();
        assert!(runs("t3", &search) && runs(path.to_str().unwrap(), ""));
        assert!(!runs("t3", "") && !runs("", &search) && !runs("/nonexistent/t3", &search));
    }
}
