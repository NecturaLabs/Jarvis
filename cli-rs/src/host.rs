//! What the engine works with in this client: the settings, the sign-in, the project and the chat.
use crate::{
    Profile,
    sessions::{Session, folder_id},
    storage, tools,
};
use anyhow::{Context, Result, ensure};
use jarvis_engine::{
    Abilities, Call, Clock, Conversation, Given, Host, Model, ModelError, Original, SearchLimits,
    Settings, Store, Submission, Tools, Workspace,
};
use jarvis_gateway::{Gateway, callers};
use jarvis_local::Local;
use jarvis_media::Media;
use serde_json::{Value, json};
use std::{
    any::Any,
    path::PathBuf,
    sync::atomic::{AtomicBool, Ordering},
    time::Duration,
};

pub struct Client {
    pub p: Profile,
    pub folder: PathBuf,
    pub session: Session,
    pub gateway: Gateway,
    pub local: Local,
    pub model: String,
    pub model_label: Option<String>,
    media: Media,
    approved_site: bool,
    identity: String,
    access: bool,
    /// The people in a call ask, not the user (ADR 0078).
    for_callers: bool,
    /// What they said in this request.
    heard: String,
}
pub type Runtime = jarvis_engine::agent::Runtime<Client>;

/// What the terminal, an editor, a script and the voice listener can each do.
pub fn abilities(channel: &str) -> Abilities {
    let all = Abilities {
        channel: channel.into(),
        os: std::env::consts::OS.into(),
        lints: true,
        outside: "web".into(),
        ..Abilities::default()
    };
    match channel {
        "interactive" => Abilities {
            shown: true,
            unlimited: true,
            waits: true,
            wakes: true,
            asks: true,
            auto_edits: true,
            changes_mode: true,
            saves_notes: true,
            reads_notes: true,
            documents: true,
            serves_sites: true,
            pictures: true,
            cites: true,
            streams: true,
            progress: true,
            ..all
        },
        "one-shot" | "listen" => Abilities {
            shown: channel == "one-shot",
            unlimited: true,
            unattended: channel == "one-shot",
            auto_edits: true,
            reads_notes: true,
            documents: true,
            ..all
        },
        "editor" => Abilities {
            shown: true,
            cites: true,
            streams: true,
            activity: true,
            outside: "file".into(),
            ..all
        },
        // The people in a call. They get no folder, no notes and no way to say yes.
        "callers" => Abilities {
            waits: true,
            hears: true,
            strict_targets: true,
            streams: true,
            progress: true,
            person: "the caller".into(),
            ..all
        },
        _ => unreachable!("no channel is called {channel:?}"),
    }
}

/// What this computer's drives say of themselves. Only this client reads it: the engine that Jarvis Web
/// starts has no such tool, since it would tell of the server's.
fn disk_health() -> Value {
    const LONGEST: Duration = Duration::from_secs(5);
    let drives = jarvis_disks::read(LONGEST);
    let home = std::env::home_dir();
    json!({"ok":true,"started":true,"text":jarvis_disks::report(&drives, home.as_deref())})
}

/// Start the agent on a chat. Outside an editor the folder must be trusted, unless the mode is
/// `yolo` or `yolofr`.
pub fn open(
    p: Profile,
    folder: PathBuf,
    channel: &'static str,
    mode: &str,
    effort: &str,
    session: Session,
) -> Result<Runtime> {
    let folder = storage::canonical(&folder)?;
    let mut gateway = Gateway::new(p.state.clone()).map_err(anyhow::Error::msg)?;
    let identity = folder_id(&folder)?;
    let callers = channel == "callers";
    let access = !callers
        && (storage::trusted(&p)?.contains(folder.to_str().context("Invalid folder")?)
            || (channel != "editor" && matches!(mode, "yolo" | "yolofr")));
    ensure!(
        access || callers || channel == "editor",
        "Trust the starting folder in a terminal first"
    );
    let sid = &session.conv.sid[session.conv.sid.len().saturating_sub(12)..];
    let mut local = Local::new(
        folder.clone(),
        p.state.clone(),
        sid,
        mode,
        channel == "editor",
    )
    .map_err(anyhow::Error::msg)?;
    local.set_one_shot(channel == "one-shot");
    local.wakes = abilities(channel).wakes;
    local.audit_rules = p.audit_rules();
    // What is too old and cannot be deleted now is deleted at the next start.
    let _ = storage::audit_log(&p).expire();
    let budget = p
        .setting("coding", "chat")
        .and_then(|i| i.get("tool_text_chars"))
        .and_then(|i| i.as_integer())
        .unwrap_or(20000)
        .clamp(500, 200000) as usize;
    local.set_budget(budget);
    let _ = local.bind_scratch(&p.temp_dir(), &session.conv.sid);
    let settings = p.agent();
    let disabled = tools::CATALOG["tools"]
        .as_array()
        .unwrap()
        .iter()
        .filter_map(|s| s["schema"]["function"]["name"].as_str())
        .filter(|name| settings.denies(name));
    gateway.configure_tools(budget, disabled);
    let host = Client {
        media: Media::new(folder.clone()),
        p,
        folder,
        session,
        gateway,
        local,
        model: String::new(),
        model_label: None,
        approved_site: false,
        identity,
        access,
        for_callers: false,
        heard: String::new(),
    };
    let mut rt = Runtime::new(host, abilities(channel), mode, effort);
    if callers {
        serve_callers(&mut rt)?;
    }
    Ok(rt)
}

/// Start the agent for the people in a call, in a chat and a folder that hold nothing of the user's.
pub fn open_for_callers(p: Profile, effort: &str) -> Result<Runtime> {
    let session = Session::callers(&p, effort)?;
    let folder = session.folder().to_owned();
    open(p, folder, "callers", "ask", effort, session)
}

/// The files and pictures of one message, read once.
pub fn submission(attachments: &[Value]) -> Result<Submission> {
    let read = jarvis_media::submission(attachments).map_err(anyhow::Error::msg)?;
    Ok(Submission {
        pictures: read.pictures,
        originals: read
            .originals
            .into_iter()
            .map(|original| {
                let (extension, kind) = (original.extension(), original.kind());
                Original {
                    bytes: original.into_bytes(),
                    extension,
                    kind,
                }
            })
            .collect(),
    })
}

/// Ends a request of callers without an answer. It is not in the catalog, since a user who typed
/// something always means Jarvis.
const SILENT: &str = "stay_silent";
const SILENT_ABOUT: &str = "Say nothing. Call it alone when what was heard was not said to you, or only repeats your own answer.";

fn not_for_callers() -> Value {
    json!({"ok":false,"reason":"blocked","text":callers::refusal()})
}

/// Work for the people in a call from now on. There is no way back.
fn serve_callers(rt: &mut Runtime) -> Result<()> {
    let silent = json!({"group":"core","effect":false,"origin":"own","schema":{"type":"function","function":{
        "name":SILENT,"description":SILENT_ABOUT,
        "parameters":{"type":"object","properties":{},"additionalProperties":false}}}});
    rt.given = Given::new(vec![(SILENT.into(), serde_json::from_value(silent)?)])
        .and_then(|own| own.narrow(callers::schemas()))
        .map_err(anyhow::Error::msg)?;
    rt.host.for_callers = true;
    rt.host.gateway.serve_callers();
    Ok(())
}

impl Client {
    /// What was heard in the call, before the request that answers it.
    pub fn hear(&mut self, words: &str) {
        words.clone_into(&mut self.heard);
    }
}

impl Host for Client {
    fn settings(&self) -> Settings {
        let mut settings = self.p.agent();
        if self.for_callers {
            settings
                .denied
                .extend(callers::refused().map(str::to_owned));
        }
        settings
    }
    fn active(&self) -> bool {
        self.session.retained()
            && self.session.current_owner(&self.p)
            && folder_id(&self.folder).is_ok_and(|v| v == self.identity)
            && (!self.access || self.local.allowed())
            && self.gateway.active()
    }
}

impl Model for Client {
    fn complete(
        &self,
        body: Value,
        cancel: &AtomicBool,
        delta: &mut dyn FnMut(Value),
        timeout: Duration,
    ) -> Result<Value, ModelError> {
        self.gateway
            .complete(body, cancel, delta, timeout)
            .map_err(|error| ModelError {
                passing: error.passing(),
                busy: error.code == "busy",
                steered: false,
                error: error.into(),
            })
    }
}

impl Client {
    fn preview(
        &mut self,
        call: &Call<'_>,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Value {
        let automatic = self.approved_site || self.local.commands_approved() || call.automatic;
        // Set aside meanwhile, so the answer can be checked against the whole client.
        let mut media = std::mem::replace(&mut self.media, Media::new(self.folder.clone()));
        let result = media.execute(call.name, call.args, cancel, &mut |action| {
            let choice = if automatic {
                "once".to_string()
            } else {
                approve(action)
            };
            if !self.active() || !self.local.allowed() || cancel.load(Ordering::Acquire) {
                return "deny".into();
            }
            if choice == "session" {
                self.approved_site = true;
            }
            choice
        });
        self.media = media;
        result
    }

    fn document(
        &mut self,
        call: &Call<'_>,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        let root = self.folder.clone();
        let mut started = false;
        let result = jarvis_documents::execute_checked(
            &root,
            call.name,
            call.args,
            cancel,
            &mut |q| {
                if call.automatic {
                    "once".into()
                } else {
                    approve(q)
                }
            },
            &mut || {
                if started
                    || !self.active()
                    || !self.local.document_allowed(call.args, call.outside)
                {
                    return false;
                }
                started = self.local.start_document(call.name, call.args).is_ok();
                started
            },
        );
        if started {
            self.local
                .finish_document(
                    call.args["output"].as_str().unwrap_or_default(),
                    result["ok"] == true,
                )
                .map_err(anyhow::Error::msg)?;
        }
        Ok(result)
    }
}

impl Tools for Client {
    fn available(&self, name: &str) -> bool {
        tools::available(&self.media, name)
    }
    fn execute(
        &mut self,
        call: Call<'_>,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        if self.for_callers && call.name == SILENT {
            return Ok(json!({"ok":true,"text":"Nothing was said.","quiet":"Nothing was said."}));
        }
        // They were not shown the rest. A model that names it anyway gets this.
        if self.for_callers && !callers::may(call.name, call.args) {
            return Ok(not_for_callers());
        }
        if let Some(refused) = self.unsent(call.name, call.args, call.outside) {
            return Ok(refused);
        }
        if tools::media(call.name) {
            let result = self.preview(&call, cancel, approve);
            self.learn(call.name, &result);
            return Ok(result);
        }
        if tools::document(call.name) {
            return self.document(&call, cancel, approve);
        }
        if call.name == "disk_health" {
            return Ok(disk_health());
        }
        let Call {
            name,
            args,
            outside,
            reviewed,
            ..
        } = call;
        let result = if name == "web_read" {
            self.gateway.execute(name, args, cancel)
        } else if name == "workspace_copy" {
            self.copy(args, cancel, approve)
        } else if !tools::local(name) {
            self.gateway.execute(name, args, cancel)
        } else if reviewed {
            self.local
                .execute_reviewed(name, args, outside, cancel, approve)
        } else {
            self.local.execute(name, args, outside, cancel, approve)
        };
        self.learn(name, &result);
        Ok(result)
    }
    fn built(&mut self, output: &str) {
        self.media.bind_build(output);
    }
    fn read_page(
        &mut self,
        args: &Value,
        cancel: &AtomicBool,
        searches: &mut SearchLimits,
    ) -> Value {
        let result = self.gateway.read_with_search_limits(args, cancel, searches);
        self.learn("web_read", &result);
        result
    }
    fn read_results(
        &self,
        found: &str,
        query: &str,
        count: usize,
        cancel: &AtomicBool,
    ) -> Vec<(String, String)> {
        self.gateway.read_results(found, query, count, cancel)
    }
}

impl Workspace for Client {
    fn access(&self) -> bool {
        self.access
    }
    fn allowed(&self) -> bool {
        self.local.allowed()
    }
    fn set_mode(&mut self, mode: &str) {
        self.gateway.clear_revisions();
        self.media.clear();
        self.approved_site = false;
        self.local.set_mode(mode);
    }
    fn begin_turn(&mut self) {
        self.local.begin_turn();
    }
    fn user_words(&mut self, words: &str) {
        self.local.user_words(words);
        self.has_web(); // Before this request is one of its turns.
        if self.for_callers {
            // Theirs are the only words of the request. A page that was read may not name what is
            // played, and a sum may be made of the numbers they said.
            self.local.user_words(&self.heard);
        }
    }
    fn begin_message(&mut self) {
        self.local.begin_message();
    }
    fn set_timeout(&mut self, command: Duration, longest: Duration) {
        self.local.set_timeout(command, longest);
    }
    fn notices(&mut self) -> Vec<String> {
        self.local.tasks().notices()
    }
    fn revisit_inspections(&mut self) {
        self.local.revisit_inspections();
    }
    fn finish_turn(&mut self, interrupted: bool) -> Result<()> {
        self.local
            .finish_turn(interrupted)
            .map_err(anyhow::Error::msg)
    }
    fn edit_denied(&self) -> bool {
        self.local.edit_denied()
    }
    fn commands_blocked(&self) -> bool {
        self.local.commands_blocked()
    }
    fn unrestricted(&self, name: &str) -> bool {
        self.local.unrestricted_local(name)
    }
    fn repeats(&self, name: &str) -> bool {
        let looks = |name| tools::lookup(name).is_some_and(|tool| tool["effect"] != true);
        let kept = matches!(name, "todo_write" | "read_guide" | "use_tools");
        let again = matches!(name, "run_command" | "write_file") || !kept && looks(name);
        again && !self.for_callers
    }
    fn automatic_file_command(&self, args: &Value) -> bool {
        self.local.automatic_file_command(args)
    }
    fn named_outside(&self, value: &str, outside: &[String]) -> bool {
        self.local.from_outside(value, outside)
    }
    fn document_allowed(&self, args: &Value, outside: &[String]) -> bool {
        self.local.document_allowed(args, outside)
    }
    fn starts_project(&self, path: &str) -> bool {
        self.local.starts_project(path)
    }
    fn has_linter(&self, path: &str) -> bool {
        self.local.has_linter(path)
    }
    fn revision_key(&self, path: &str) -> Option<String> {
        self.local.revision_key(path)
    }
    fn reads_anew(&mut self, path: &str) -> bool {
        self.local.reads_anew(path)
    }
    fn shown_args(&self, args: &Value) -> Value {
        self.local.shown_args(args)
    }
    fn recovery(&self) -> Value {
        self.local.recovery()
    }
    fn interrupted_changes(&self) -> String {
        self.local.interrupted_changes()
    }
    fn this_pc(&self) -> String {
        self.local.this_pc()
    }
    fn opening(&self) -> Option<String> {
        self.for_callers.then(|| {
            let clock = if self.settings().day_clock {
                "24-hour"
            } else {
                "12-hour"
            };
            let guide = jarvis_contracts::CALLERS_GUIDE.trim_end();
            format!(
                "{guide}\n\nToday is {}. Say times in the {clock} clock.",
                self.today()
            )
        })
    }
    fn preferences(&self) -> Value {
        if self.for_callers {
            return Value::Null;
        }
        self.local.preferences()
    }
    fn saved_notes(&self) -> String {
        if self.for_callers {
            return String::new();
        }
        self.local.saved_notes()
    }
    fn remember(&mut self, args: &Value, seen: &[String]) -> Value {
        if self.for_callers {
            return not_for_callers();
        }
        let conv = &self.session.conv;
        let earlier = conv.turns().iter().map(|turn| &turn["request"]);
        let chat: Vec<_> = earlier
            .chain([&conv.data["summary"]])
            .filter_map(Value::as_str)
            .collect();
        self.local.remember_note(args, seen, &chat.join("\n"))
    }
    fn has_scratch(&self) -> bool {
        self.local.scratch_dir().is_some()
    }
    fn stage_attachment(&self, original: &Original) -> Option<String> {
        self.local
            .stage_attachment(original.extension, &original.bytes)
    }
    fn persist_output(&self, call: &str, text: &str) -> Option<PathBuf> {
        if self.for_callers {
            return None; // The model is told the file's path, and could say it.
        }
        self.local.persist_tool_output(call, text)
    }
}

impl Store for Client {
    fn conversation(&self) -> &Conversation {
        &self.session.conv
    }
    fn conversation_mut(&mut self) -> &mut Conversation {
        &mut self.session.conv
    }
    fn retained(&self) -> bool {
        self.session.retained()
    }
    fn verify_revision(&self) -> Result<()> {
        self.session.verify_revision()
    }
    fn save(&mut self) -> Result<()> {
        self.session.save(&self.p)
    }
    fn save_turn(&mut self, media: &[Original]) -> Result<()> {
        self.session.save_turn(&self.p, media)
    }
    fn compact_lease(&self) -> Result<Box<dyn Any>> {
        Ok(Box::new(self.session.compact_lease()?))
    }
    fn check_compaction_claim(&self, input: &str) -> Result<bool> {
        self.session.check_compaction_claim(&self.p, input)
    }
    fn record_compaction_attempt(&self, input: &str) -> Result<()> {
        self.session.record_compaction_attempt(&self.p, input)
    }
    fn backup_for_compaction(&self) -> Result<()> {
        self.session.backup_for_compaction(&self.p)
    }
    fn audit(&self, event: &Value) -> Result<()> {
        storage::audit(&self.p, event)
    }
}

impl Clock for Client {
    /// The tests go through every try, only faster.
    #[cfg(test)]
    fn retry_pause(&self, tries: u32) -> Duration {
        Duration::from_millis(1) * (1 << tries.min(6))
    }
}

#[cfg(test)]
mod address_tests;
mod addresses;
#[cfg(test)]
mod callers_tests;
mod copies;
#[cfg(test)]
pub mod tests {
    use super::*;
    use std::{fs, path::Path};

    /// Signed in at this server, with every folder of its own.
    pub fn profile(root: &Path, server: &str) -> Profile {
        let p = Profile {
            state: root.join("state"),
            config: root.join("config"),
            cache: root.join("cache"),
            settings: Default::default(),
        };
        sign_in(&p.state, server, "fixed");
        p
    }
    /// A signed-in chat in a trusted folder.
    pub fn chat(server: &str) -> Result<(tempfile::TempDir, Runtime)> {
        let tmp = tempfile::tempdir()?;
        let folder = tmp.path().join("project");
        fs::create_dir(&folder)?;
        let folder = storage::canonical(&folder)?;
        let p = profile(tmp.path(), server);
        jarvis_local::trust(&folder, &p.state).unwrap();
        let conv = Session::terminal(&p, &folder, "low", None)?;
        let rt = open(p, folder, "interactive", "ask", "low", conv)?;
        Ok((tmp, rt))
    }
    fn sign_in(state: &Path, server: &str, login: &str) {
        let grant = json!({
            "server":server,"access_token":"fixture","refresh_token":"test",
            "expires_at":9000000000.0,"login_id":login
        });
        crate::profile::atomic(
            &state.join("tester-auth.json"),
            grant.to_string().as_bytes(),
        )
        .unwrap();
    }
    const SERVER: &str = "http://127.0.0.1:1";

    #[test]
    fn each_way_to_use_the_client_has_its_own_abilities() {
        type Has = fn(&Abilities) -> bool;
        let ways = ["interactive", "one-shot", "listen", "editor", "callers"];
        // In that order: whether it can.
        let table: [(&str, Has, [bool; 5]); 20] = [
            (
                "unlimited",
                |a| a.unlimited,
                [true, true, true, false, false],
            ),
            ("waits", |a| a.waits, [true, false, false, false, true]),
            ("asks", |a| a.asks, [true, false, false, false, false]),
            (
                "unattended",
                |a| a.unattended,
                [false, true, false, false, false],
            ),
            (
                "auto_edits",
                |a| a.auto_edits,
                [true, true, true, false, false],
            ),
            (
                "changes_mode",
                |a| a.changes_mode,
                [true, false, false, false, false],
            ),
            (
                "saves_notes",
                |a| a.saves_notes,
                [true, false, false, false, false],
            ),
            (
                "reads_notes",
                |a| a.reads_notes,
                [true, true, true, false, false],
            ),
            (
                "documents",
                |a| a.documents,
                [true, true, true, false, false],
            ),
            (
                "serves_sites",
                |a| a.serves_sites,
                [true, false, false, false, false],
            ),
            (
                "pictures",
                |a| a.pictures,
                [true, false, false, false, false],
            ),
            ("cites", |a| a.cites, [true, false, false, true, false]),
            ("streams", |a| a.streams, [true, false, false, true, true]),
            (
                "progress",
                |a| a.progress,
                [true, false, false, false, true],
            ),
            (
                "activity",
                |a| a.activity,
                [false, false, false, true, false],
            ),
            ("drafts", |a| a.drafts || a.checkpoints, [false; 5]),
            (
                "outside",
                |a| a.outside == "web",
                [true, true, true, false, true],
            ),
            ("hears", |a| a.hears, [false, false, false, false, true]),
            (
                "strict_targets",
                |a| a.strict_targets,
                [false, false, false, false, true],
            ),
            (
                "person",
                |a| a.person == "the caller",
                [false, false, false, false, true],
            ),
        ];
        for (name, has, expected) in table {
            assert_eq!(ways.map(|way| has(&abilities(way))), expected, "{name}");
        }
        for way in ways {
            assert_eq!(abilities(way).channel, way);
        }
    }

    type End = fn(&Path, &Path);
    /// What can end the access to a chat while a question is open.
    const ENDS: &[(&str, End)] = &[
        ("signed out", |state, _| {
            fs::remove_file(state.join("tester-auth.json")).unwrap();
        }),
        ("another account", |state, _| {
            sign_in(state, SERVER, "another");
        }),
        ("no longer trusted", |state, folder| {
            jarvis_local::untrust(folder, state).unwrap();
        }),
        // Windows lets nobody move a folder that is in use.
        #[cfg(unix)]
        ("another folder in its place", |_, folder| {
            fs::rename(folder, folder.with_extension("old")).unwrap();
            fs::create_dir(folder).unwrap();
            fs::write(folder.join("index.html"), "Another page").unwrap();
        }),
    ];

    #[test]
    fn a_chat_is_active_only_with_its_owner_its_folder_and_trust() -> Result<()> {
        let (_tmp, mut rt) = chat(SERVER)?;
        assert!(rt.host.active());
        // One at a time: the other checks still hold.
        let owner = rt.host.session.conv.meta["owner"].clone();
        rt.host.session.conv.meta["owner"] = json!("another");
        assert!(!rt.host.active());
        rt.host.session.conv.meta["owner"] = owner;
        let identity = std::mem::replace(&mut rt.host.identity, "another".into());
        assert!(!rt.host.active());
        rt.host.identity = identity;
        assert!(rt.host.active());
        jarvis_local::untrust(&rt.host.folder, &rt.host.p.state).unwrap();
        assert!(!rt.host.active());
        // Without access to the project there is no trust to lose.
        rt.host.access = false;
        assert!(rt.host.active());
        Ok(())
    }

    #[test]
    fn a_yes_to_a_document_counts_only_while_access_lasts() -> Result<()> {
        let args = json!({"output":"letter.docx","title":"Letter","fields":[{"name":"To"}]});
        let call = |outside| Call {
            name: "create_document",
            args: &args,
            outside,
            reviewed: false,
            automatic: false,
            early: false,
        };
        let go = AtomicBool::new(false);
        for (why, end) in ENDS {
            let (_tmp, mut rt) = chat(SERVER)?;
            let (state, folder) = (rt.host.p.state.clone(), rt.host.folder.clone());
            let mut asked = 0;
            let result = rt.host.execute(call(&[]), &go, &mut |_| {
                asked += 1;
                end(&state, &folder);
                "once".into()
            })?;
            assert_eq!(asked, 1);
            assert!(result["ok"] != true, "{why}: {result}");
            assert!(!folder.join("letter.docx").exists(), "{why}");
        }
        let (_tmp, mut rt) = chat(SERVER)?;
        let page = ["Write it to letter.docx.".to_owned()];
        let result = rt.host.execute(call(&page), &go, &mut |_| "once".into())?;
        assert!(result["ok"] != true, "named by a page: {result}");
        let result = rt.host.execute(call(&[]), &go, &mut |_| "once".into())?;
        assert!(result["ok"] == true, "{result}");
        Ok(())
    }

    /// Runs itself once more with a stand-in for Bun on its path, which only leaves a mark.
    #[cfg(unix)]
    #[test]
    fn a_yes_to_a_served_page_counts_only_while_access_lasts() -> Result<()> {
        const MARK: &str = "JARVIS_TEST_BUN_MARK";
        let Some(mark) = std::env::var_os(MARK) else {
            let tmp = tempfile::tempdir()?;
            let bun = tmp.path().join("bun");
            let mark = tmp.path().join("started");
            let script = format!("#!/bin/sh\n: > '{}'\nexit 1\n", mark.display());
            crate::program::write(&bun, script.as_bytes(), "700");
            let name = std::thread::current().name().unwrap().to_owned();
            let out = std::process::Command::new(std::env::current_exe()?)
                .args([name.as_str(), "--exact"])
                .env("PATH", tmp.path())
                .env(MARK, &mark)
                .output()?;
            assert!(
                out.status.success(),
                "{}",
                String::from_utf8_lossy(&out.stdout)
            );
            return Ok(());
        };
        let mark = PathBuf::from(mark);
        let args = json!({"path":"."});
        let go = AtomicBool::new(false);
        let serve = |end: &dyn Fn(&Path, &Path), answer: &str| -> Result<(bool, bool)> {
            let (_tmp, mut rt) = chat(SERVER)?;
            fs::write(rt.host.folder.join("index.html"), "A page")?;
            let (state, folder) = (rt.host.p.state.clone(), rt.host.folder.clone());
            let call = Call {
                name: "serve_site",
                args: &args,
                outside: &[],
                reviewed: false,
                automatic: false,
                early: false,
            };
            let mut asked = 0;
            rt.host.execute(call, &go, &mut |_| {
                asked += 1;
                end(&state, &folder);
                answer.into()
            })?;
            assert_eq!(asked, 1);
            let started = fs::remove_file(&mark).is_ok();
            Ok((started, rt.host.approved_site))
        };
        for (why, end) in ENDS {
            assert_eq!(serve(&end, "session")?, (false, false), "{why}");
        }
        assert_eq!(serve(&|_, _| {}, "deny")?, (false, false));
        assert_eq!(serve(&|_, _| {}, "once")?, (true, false));
        assert_eq!(serve(&|_, _| {}, "session")?, (true, true));
        Ok(())
    }
}
