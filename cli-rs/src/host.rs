//! What the engine works with in this client: the settings, the sign-in, the project and the chat.
use crate::{
    Profile,
    sessions::{Session, folder_id},
    storage, tools,
};
use anyhow::{Context, Result, ensure};
use jarvis_engine::{
    Abilities, Call, Clock, Conversation, Host, Model, ModelError, Original, SearchLimits,
    Settings, Store, Submission, Tools, Workspace,
};
use jarvis_gateway::Gateway;
use jarvis_local::Local;
use jarvis_media::Media;
use serde_json::Value;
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
}
pub type Runtime = jarvis_engine::agent::Runtime<Client>;

/// What the terminal, an editor and a script can each do.
pub fn abilities(channel: &str) -> Abilities {
    let all = Abilities {
        channel: channel.into(),
        os: std::env::consts::OS.into(),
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
        "one-shot" => Abilities {
            unlimited: true,
            unattended: true,
            auto_edits: true,
            reads_notes: true,
            documents: true,
            ..all
        },
        _ => Abilities {
            cites: true,
            streams: true,
            activity: true,
            outside: "file".into(),
            ..all
        },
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

impl Host for Client {
    fn settings(&self) -> Settings {
        self.p.agent()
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
        self.media
            .execute(call.name, call.args, cancel, &mut |action| {
                let choice = if automatic {
                    "once".to_string()
                } else {
                    approve(action)
                };
                if !self.gateway.active()
                    || !self.local.allowed()
                    || !self.session.retained()
                    || cancel.load(Ordering::Acquire)
                {
                    return "deny".into();
                }
                if choice == "session" {
                    self.approved_site = true;
                }
                choice
            })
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
        self.local.preferences()
    }
    fn saved_notes(&self) -> String {
        self.local.saved_notes()
    }
    fn remember(&mut self, args: &Value, seen: &[String]) -> Value {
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
