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
            unlimited: true,
            waits: true,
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
            unlimited: true,
            unattended: channel == "one-shot",
            auto_edits: true,
            reads_notes: true,
            documents: true,
            ..all
        },
        "editor" => Abilities {
            cites: true,
            streams: true,
            activity: true,
            outside: "file".into(),
            ..all
        },
        _ => unreachable!("no channel is called {channel:?}"),
    }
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
    let access = storage::trusted(&p)?.contains(folder.to_str().context("Invalid folder")?)
        || (channel != "editor" && matches!(mode, "yolo" | "yolofr"));
    ensure!(
        access || channel == "editor",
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
    };
    Ok(Runtime::new(host, abilities(channel), mode, effort))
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

fn not_for_callers() -> Value {
    json!({"ok":false,"reason":"blocked","text":callers::refusal()})
}

/// Work for the people in a call from now on. There is no way back.
#[cfg_attr(
    not(test),
    expect(
        dead_code,
        reason = "the mode that begins it comes with the next change"
    )
)]
pub fn serve_callers(rt: &mut Runtime) -> Result<()> {
    rt.given = Given::default()
        .narrow(callers::schemas())
        .map_err(anyhow::Error::msg)?;
    rt.host.for_callers = true;
    rt.host.gateway.serve_callers();
    Ok(())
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
        // They were not shown the rest. A model that names it anyway gets this.
        if self.for_callers && !callers::may(call.name, call.args) {
            return Ok(not_for_callers());
        }
        if tools::media(call.name) {
            return Ok(self.preview(&call, cancel, approve));
        }
        if tools::document(call.name) {
            return self.document(&call, cancel, approve);
        }
        let Call {
            name,
            args,
            outside,
            reviewed,
            ..
        } = call;
        Ok(if !tools::local(name) {
            self.gateway.execute(name, args, cancel)
        } else if reviewed {
            self.local
                .execute_reviewed(name, args, outside, cancel, approve)
        } else {
            self.local.execute(name, args, outside, cancel, approve)
        })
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
        self.gateway.read_with_search_limits(args, cancel, searches)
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
    }
    fn begin_message(&mut self) {
        self.local.begin_message();
    }
    fn set_timeout(&mut self, command: Duration) {
        self.local.set_timeout(command);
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
    fn revision_key(&self, path: &str) -> Option<String> {
        self.local.revision_key(path)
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
        self.local.remember_note(args, seen)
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
mod callers_tests;
#[cfg(test)]
pub mod tests {
    use super::*;
    use std::{fs, path::Path};

    /// A signed-in chat in a trusted folder.
    pub fn chat(server: &str) -> Result<(tempfile::TempDir, Runtime)> {
        let tmp = tempfile::tempdir()?;
        let folder = tmp.path().join("project");
        fs::create_dir(&folder)?;
        let folder = storage::canonical(&folder)?;
        let p = Profile {
            state: tmp.path().join("state"),
            config: tmp.path().join("config"),
            cache: tmp.path().join("cache"),
            settings: Default::default(),
        };
        sign_in(&p.state, server, "fixed");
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
        let ways = ["interactive", "one-shot", "listen", "editor"];
        // In that order: whether it can.
        let table: [(&str, Has, [bool; 4]); 17] = [
            ("unlimited", |a| a.unlimited, [true, true, true, false]),
            ("waits", |a| a.waits, [true, false, false, false]),
            ("asks", |a| a.asks, [true, false, false, false]),
            ("unattended", |a| a.unattended, [false, true, false, false]),
            ("auto_edits", |a| a.auto_edits, [true, true, true, false]),
            (
                "changes_mode",
                |a| a.changes_mode,
                [true, false, false, false],
            ),
            (
                "saves_notes",
                |a| a.saves_notes,
                [true, false, false, false],
            ),
            ("reads_notes", |a| a.reads_notes, [true, true, true, false]),
            ("documents", |a| a.documents, [true, true, true, false]),
            (
                "serves_sites",
                |a| a.serves_sites,
                [true, false, false, false],
            ),
            ("pictures", |a| a.pictures, [true, false, false, false]),
            ("cites", |a| a.cites, [true, false, false, true]),
            ("streams", |a| a.streams, [true, false, false, true]),
            ("progress", |a| a.progress, [true, false, false, false]),
            ("activity", |a| a.activity, [false, false, false, true]),
            ("drafts", |a| a.drafts || a.checkpoints, [false; 4]),
            ("outside", |a| a.outside == "web", [true, true, true, false]),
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
        use std::os::unix::fs::PermissionsExt;
        const MARK: &str = "JARVIS_TEST_BUN_MARK";
        let Some(mark) = std::env::var_os(MARK) else {
            let tmp = tempfile::tempdir()?;
            let bun = tmp.path().join("bun");
            let mark = tmp.path().join("started");
            fs::write(
                &bun,
                format!("#!/bin/sh\n: > '{}'\nexit 1\n", mark.display()),
            )?;
            fs::set_permissions(&bun, fs::Permissions::from_mode(0o700))?;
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
