//! Local tools for the standalone Jarvis client.
//!
//! See the crate README for the turn, permission and result contracts.
mod args;
pub mod auditlog;
mod calc;
mod checks;
#[cfg(target_os = "linux")]
pub mod confined;
pub mod copies;
mod encoding;
mod files;
mod find;
mod folders;
mod fraction;
mod instructions;
#[cfg(target_os = "linux")]
pub mod layout;
mod notes;
mod pages;
pub mod places;
mod powershell;
mod process;
mod provenance;
mod recovery;
mod scratch;
mod shut;
mod storage;
mod tasks;
mod trust;

pub use args::TOOLS;
pub use calc::{Sources as Numbers, work_out};
pub use folders::Folders;
pub use jarvis_secrets::{credential_input, is_secret_field};
pub use notes::{note_block, outside_note};
pub use provenance::{from_outside, owned, owns_effect, repeats};
pub use trust::{
    canonical as project_path, display_folder, is_trusted, trust, trusted_paths, untrust,
};

use auditlog::AuditLog;
use places::Places;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
pub use shut::Shut;
use std::collections::{HashMap, HashSet};
use std::io;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
pub use storage::Dir as ProfileDir;
use storage::{Dir, Identity};
pub use tasks::{Event, Guard, MOST as MOST_TASKS, Shown, Tasks, shortened};

const LIMIT: usize = 256 * 1024;
/// The longest file that is changed where nobody has to look the change over.
const EDIT: usize = 4 * 1024 * 1024;
const SCAN: usize = 16 * 1024 * 1024;

fn digest(data: impl AsRef<[u8]>) -> String {
    jarvis_contracts::words::hex(&Sha256::digest(data.as_ref()))
}
fn valid_digest(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}
fn random_id() -> io::Result<String> {
    let mut bytes = [0u8; 16];
    getrandom::fill(&mut bytes).map_err(|_| io::Error::other("Randomness unavailable."))?;
    Ok(format!("{:032x}", u128::from_le_bytes(bytes)))
}
fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
fn inert(text: &str) -> String {
    text.replace('<', "&lt;").replace('>', "&gt;")
}

/// Whether a text that begins with `<` could end the data it stands in or pass for a part of the chat.
/// The names in such marks are common in code (`Vec<User>`, `i < data.length`), so it has to be a
/// whole mark.
pub(crate) fn forges(text: &str) -> bool {
    const MARKS: [&str; 23] = [
        "data",
        "persisted-output",
        "heard",
        "tool",
        "tool_call",
        "tool_calls",
        "tool_response",
        "function",
        "function_call",
        "function_calls",
        "invoke",
        "parameter",
        "think",
        "thinking",
        "reasoning",
        "system",
        "system-reminder",
        "user",
        "assistant",
        "start_of_turn",
        "end_of_turn",
        "bos",
        "eos",
    ];
    // Without the characters that do not show, which could hide one.
    let near: String = text[1..]
        .chars()
        .filter(|c| c.is_ascii() && (!c.is_ascii_control() || c.is_ascii_whitespace()))
        .take(64)
        .collect();
    let mark = near.trim_start();
    let end = mark.strip_prefix('/');
    let mark = end.unwrap_or(mark).trim_start();
    if let Some(special) = mark.strip_prefix('|') {
        return special.starts_with(|c: char| c.is_ascii_alphanumeric());
    }
    let part = |c: char| c.is_ascii_alphanumeric() || matches!(c, '_' | '-');
    let (name, after) = mark.split_at(mark.find(|c| !part(c)).unwrap_or(mark.len()));
    if end.is_some() {
        return name.starts_with("jarvis") || MARKS.iter().any(|m| m.eq_ignore_ascii_case(name));
    }
    near.starts_with(name)
        && (name.starts_with("jarvis") || MARKS.contains(&name))
        && (after.is_empty() || after.starts_with([' ', '\t', '\r', '\n', '>', '=', '/']))
}

/// Text of a file or a command between the marks of data. Its brackets stay as they are, so that
/// code reads as it is written, except where they could end the data or pass for a part of the chat.
pub(crate) fn quoted(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(at) = rest.find('<') {
        out.push_str(&rest[..at]);
        out.push_str(if forges(&rest[at..]) { "&lt;" } else { "<" });
        rest = &rest[at + 1..];
    }
    out + rest
}

fn action_hash(op: &str, args: &Value) -> String {
    // Keep Python's sorted, ASCII-escaped identity even when the application uses preserve_order.
    let mut canonical = json!({"args":args,"op":op});
    canonical.sort_all_objects();
    let raw = canonical.to_string();
    if raw.bytes().all(|b| b < 127) {
        return digest(raw);
    }
    let mut escaped = String::new();
    for unit in raw.encode_utf16() {
        if unit < 127 {
            escaped.push(unit as u8 as char);
        } else {
            escaped.push_str(&format!("\\u{unit:04x}"));
        }
    }
    digest(escaped)
}

type Result<T> = std::result::Result<T, Error>;

#[derive(Debug)]
struct Error {
    category: &'static str,
    reason: &'static str,
    text: String,
    source: &'static str,
}

impl Error {
    fn new(category: &'static str, reason: &'static str, text: impl Into<String>) -> Self {
        Self {
            category,
            reason,
            text: text.into(),
            source: "tool",
        }
    }
    fn denied(s: &str) -> Self {
        Self::new("denied", "denied", s)
    }
    fn invalid(s: &str) -> Self {
        Self::new("invalid", "invalid", s)
    }
    fn stale() -> Self {
        Self::new(
            "stale",
            "stale",
            "File or folder changed. Read it again before editing.",
        )
    }
    fn blocked(reason: &'static str, s: &str) -> Self {
        Self::new("blocked", reason, s)
    }
    fn cancelled() -> Self {
        Self::new("cancelled", "cancelled", "Action cancelled.")
    }
    fn uncertain() -> Self {
        Self::new(
            "uncertain",
            "receipt_failed",
            "The edit may have been published. Inspect the file before continuing.",
        )
    }
    fn value(self) -> Value {
        let uncertain = self.category == "uncertain";
        json!({"ok":false,"text":self.text,"category":self.category,"reason":self.reason,"source":self.source,
            "uncertain":uncertain,"acted":uncertain,"dispatched":uncertain})
    }
}

const MISSING: &str = "File or folder not found in this project.";
const NO_ACCESS: &str = "Permission denied for this file or folder.";

impl From<io::Error> for Error {
    fn from(e: io::Error) -> Self {
        match e.kind() {
            io::ErrorKind::NotFound => Self::invalid(MISSING),
            io::ErrorKind::PermissionDenied => Self::invalid(NO_ACCESS),
            io::ErrorKind::Interrupted => Self::cancelled(),
            io::ErrorKind::AlreadyExists => Self::stale(),
            io::ErrorKind::WouldBlock => {
                Self::invalid("Another Jarvis is changing files here. Try again in a moment.")
            }
            _ => Self::invalid(
                "Choose an accessible, single-link regular file or directory within the size limit.",
            ),
        }
    }
}

#[derive(PartialEq, Eq, Clone, Copy)]
enum Mode {
    Ask,
    Auto,
    Plan,
    ReadOnly,
    Yolo,
    Yolofr,
    Invalid,
}
impl Mode {
    fn parse(mode: &str, editor: bool) -> Self {
        match mode {
            "ask" => Self::Ask,
            "auto_edit" if !editor => Self::Auto,
            "plan" => Self::Plan,
            "read_only" => Self::ReadOnly,
            "yolo" => Self::Yolo,
            "yolofr" if !editor => Self::Yolofr,
            "auto_edit" | "yolofr" => Self::Ask,
            _ => Self::Invalid,
        }
    }
    fn automatic(self) -> bool {
        matches!(self, Self::Yolo | Self::Yolofr)
    }
    fn unrestricted(self) -> bool {
        self == Self::Yolofr
    }
}

#[derive(Default)]
struct Turn {
    message: u64,
    batch: bool,
    review_automatic: bool,
    owner: String,
    evidence: Vec<provenance::Evidence>,
    outside: HashSet<String>,
    inspections: HashMap<String, files::Inspection>,
    /// What of each file the model has in front of it.
    given: HashMap<String, pages::Given>,
    entries: HashMap<String, String>,
    /// What the commands of this request printed, as the model was shown it.
    printed: Vec<String>,
    created: HashMap<String, String>,
    refused: HashSet<String>,
    /// Files whose replacement by a much shorter text was questioned, and in which message.
    shrunk: HashMap<String, u64>,
    /// The replacements that were questioned, each by its file, and in which message.
    reviews: HashMap<String, (String, u64)>,
    edit_denied: bool,
    command_stop: bool,
    denied: HashSet<String>,
    numbers: calc::Sources,
    /// Its first file was looked at for notes of a project.
    noted: bool,
}

/// One live local session. Session permissions are deliberately kept out of storage.
pub struct Local {
    root: PathBuf,
    /// Names this project's own saved notes.
    project: String,
    identity: Identity,
    state: PathBuf,
    protected: Vec<PathBuf>,
    mode: Mode,
    editor: bool,
    commands: bool,
    one_shot: bool,
    directories: HashMap<PathBuf, Identity>,
    journal: recovery::Journal,
    scratch: Option<(PathBuf, Identity)>,
    /// Whether files bring the notes of their project along.
    notes: bool,
    turn: Turn,
    /// Searches that were cut and can go on, the newest first.
    cuts: std::collections::VecDeque<find::Cut>,
    /// How long one search may take before it tells what it has.
    pub patience: Duration,
    /// The home folder and the drives, if not those of this PC.
    pub places: Option<Places>,
    tasks: tasks::Owner,
    /// A command may go on beside the chat.
    pub keeps: bool,
    /// A turn begins by itself when a command in the background ends.
    pub wakes: bool,
    /// How commands start where another program of the same user must not reach this one.
    #[cfg(target_os = "linux")]
    pub confinement: Option<std::sync::Arc<confined::Confinement>>,
    /// Where the next command may write, among what `confinement` allows.
    #[cfg(target_os = "linux")]
    pub reach: confined::Reach,
    /// Another program decides on each edit and command: whose words name a file is nothing to go by where
    /// all that can change is the user's own.
    pub actions_checked: bool,
    /// What the user's settings say of the audit log.
    pub audit_rules: auditlog::Rules,
    /// Works as in Jarvis Web, where nobody sees a change before it is made: reading a part of a
    /// file is enough to change that part. Replacing a whole file takes having read all of it, and
    /// is questioned once.
    pub hosted: bool,
    /// Files and folders that none of its tools reads, lists or changes.
    pub shut: shut::Shut,
    /// Where the user is, for the times that a listing tells.
    pub zone: jiff::tz::TimeZone,
    timeout: Duration,
    longest: Duration,
    budget: usize,
}

impl Local {
    /// Bind a canonical project and its private session without granting trust.
    pub fn new(
        folder: PathBuf,
        state: PathBuf,
        session: &str,
        mode: &str,
        editor: bool,
    ) -> std::result::Result<Self, String> {
        let mode = Mode::parse(mode, editor);
        if mode == Mode::Invalid {
            return Err("Unknown permission mode.".into());
        }
        let root = trust::canonical(&folder).map_err(|_| "Invalid project folder.")?;
        let (identity, lasting) = Dir::open(&root, false)
            .and_then(|d| Ok((d.identity()?, d.lasting_identity()?)))
            .map_err(|_| "Invalid project folder.")?;
        let state = trust::absolute(&state).map_err(|_| "Invalid state directory.")?;
        let protected = trust::protected_dirs(&state, &root);
        let named = |id: storage::Identity| digest(format!("{}:{}:{}", root.display(), id.0, id.1));
        let (project, folder) = (named(identity), named(lasting));
        let journal = recovery::Journal::load(&state, session, project.clone(), folder)?;
        let mut local = Self {
            #[cfg(target_os = "linux")]
            confinement: None,
            #[cfg(target_os = "linux")]
            reach: confined::Reach::default(),
            actions_checked: false,
            audit_rules: auditlog::Rules::default(),
            hosted: false,
            shut: shut::Shut::default(),
            zone: jiff::tz::TimeZone::system(),
            root,
            project,
            identity,
            state,
            protected,
            mode,
            editor,
            commands: false,
            one_shot: false,
            directories: HashMap::new(),
            journal,
            scratch: None,
            notes: false,
            turn: Turn::default(),
            cuts: Default::default(),
            patience: Duration::from_secs(5),
            places: None,
            tasks: tasks::Owner(Tasks::default(), true),
            keeps: true,
            wakes: false,
            timeout: Duration::from_secs(180),
            longest: Duration::from_secs(600),
            budget: 20000,
        };
        local.reconcile();
        Ok(local)
    }

    pub fn set_mode(&mut self, mode: &str) {
        if self.mode != Mode::ReadOnly {
            self.mode = Mode::parse(mode, self.editor);
        }
        self.clear_grants();
        self.refresh_checks();
    }
    pub fn clear_grants(&mut self) {
        self.commands = false;
        self.directories.clear();
    }
    pub fn commands_approved(&self) -> bool {
        self.commands
    }
    /// Activate the noninteractive terminal's exact-edit policy, never an editor override.
    pub fn set_one_shot(&mut self, enabled: bool) {
        self.one_shot = enabled && !self.editor;
    }
    pub fn unrestricted_local(&self, name: &str) -> bool {
        self.mode.unrestricted()
            && matches!(
                name,
                "list_files" | "search_files" | "read_file" | "write_file" | "run_command"
            )
    }
    /// The arguments as the person sees them: a path in the project without the project's own folder.
    pub fn shown_args(&self, args: &Value) -> Value {
        let mut shown = args.clone();
        for key in ["path", "output"] {
            if let Some(raw) = args[key].as_str()
                && std::path::Path::new(raw.trim()).is_absolute()
                && let Ok(path) = self.resolve(raw)
                && path.starts_with(&self.root)
            {
                shown[key] = json!(self.label(&path));
            }
        }
        // Commands already start in the project folder.
        if let Some((folder, rest)) = args["command"]
            .as_str()
            .and_then(|s| s.trim_start().strip_prefix("cd ")?.split_once("&&"))
            && std::path::Path::new(folder.trim().trim_matches(['"', '\'']))
                .components()
                .eq(self.root.components())
        {
            shown["command"] = json!(rest.trim_start());
        }
        shown
    }
    /// Opaque key for associating successful reads with the same local target.
    /// Resolving a key does not authorize reading or changing the file.
    pub fn revision_key(&self, path: &str) -> Option<String> {
        self.resolve(path).ok().map(|p| digest(self.label(&p)))
    }
    /// Whether a file that was read here now holds something else. Its pages may be read again.
    pub fn reads_anew(&mut self, path: &str) -> bool {
        let Ok(path) = self.resolve(path) else {
            return false;
        };
        let Some(read) = self.turn.inspections.get(&self.label(&path)) else {
            return false;
        };
        let changed =
            storage::read(&path, SCAN).is_ok_and(|(_, now)| now.revision != read.revision);
        if changed {
            self.forget_pages(&path);
        }
        changed
    }
    /// Revoke a read baseline if the caller dropped or further shortened this page.
    pub fn discard_read(&mut self, path: &str) {
        if let Ok(path) = self.resolve(path) {
            self.turn.inspections.remove(&self.label(&path));
            self.forget_pages(&path);
        }
    }
    /// New direction or lost context permits rereading, never replaying effects.
    pub fn revisit_inspections(&mut self) {
        self.turn.given.clear();
    }
    fn forget_pages(&mut self, path: &std::path::Path) {
        self.turn.given.remove(&self.label(path));
    }
    /// How long a command is waited for unless it says otherwise, and how long at most.
    pub fn set_timeout(&mut self, timeout: Duration, longest: Duration) {
        self.timeout = timeout.min(longest);
        self.longest = longest;
    }
    /// Has the commands beside the chat outlive this: whoever calls keeps the list.
    pub fn share(&mut self, tasks: Tasks) {
        self.tasks = tasks::Owner(tasks, false);
    }
    /// The commands of this chat that run in the background.
    pub fn tasks(&self) -> &Tasks {
        &self.tasks.0
    }
    pub fn set_budget(&mut self, chars: usize) {
        self.budget = chars.clamp(256, SCAN);
    }
    /// Bind a private 0700 per-session scratch directory for commands and persisted outputs.
    pub fn bind_scratch(
        &mut self,
        base: &std::path::Path,
        session: &str,
    ) -> std::result::Result<PathBuf, String> {
        let bound = scratch::bind(base, session)?;
        let path = bound.0.clone();
        self.scratch = Some(bound);
        Ok(path)
    }
    pub fn scratch_dir(&self) -> Option<&std::path::Path> {
        self.scratch.as_ref().map(|(path, _)| path.as_path())
    }
    /// Stage a copy for local tools. Never follow an attachment name from the user.
    pub fn stage_attachment(&self, extension: &str, bytes: &[u8]) -> Option<String> {
        if !self.allowed() || !extension.bytes().all(|b| b.is_ascii_alphanumeric()) {
            return None;
        }
        let (path, expected) = self.scratch.as_ref()?;
        let dir = storage::Dir::open(path, false).ok()?;
        if dir.identity().ok()? != *expected || !dir.owned_by_user().ok()? {
            return None;
        }
        let name = format!("attachment-{}.{}", random_id().ok()?, extension);
        dir.stage(bytes, 0o600, || Ok(()))
            .ok()?
            .publish(&name, false)
            .ok()?;
        Some(name)
    }
    /// Save an oversized or microcompacted tool result into `<scratch>/tool-results/`.
    pub fn persist_tool_output(&self, call_id: &str, content: &str) -> Option<PathBuf> {
        let (dir, id) = self.scratch.as_ref()?;
        scratch::persist_output(dir, *id, call_id, content)
    }
    pub fn begin_turn(&mut self) {
        self.turn = Turn::default();
        self.refresh_checks();
    }
    /// Call before each assistant message when executing more than one tool call per message.
    pub fn begin_message(&mut self) {
        self.turn.batch = true;
        self.turn.numbers.next_message();
        self.turn.message += 1;
    }
    /// Only the user's own request and subsequent trusted steers belong here.
    pub fn user_words(&mut self, text: &str) {
        self.turn.owner.push('\n');
        self.turn.owner.push_str(text);
        self.turn.numbers.add(text);
    }
    /// The numbers that somebody gave the model in this request.
    pub fn numbers(&mut self) -> &mut Numbers {
        &mut self.turn.numbers
    }
    pub fn commands_blocked(&self) -> bool {
        self.turn.edit_denied || self.turn.command_stop
    }
    pub fn edit_denied(&self) -> bool {
        self.turn.edit_denied
    }
    /// What was refused in this turn, for a process that takes it over.
    pub fn refusals(&self) -> Value {
        json!({"files":self.turn.refused,"actions":self.turn.denied,"edits":self.turn.edit_denied,
            "commands":self.turn.command_stop})
    }
    /// The request goes on after a restart. Only the user's cancel makes the next one start with
    /// care.
    pub fn go_on(&mut self, recovering: bool) {
        self.journal.go_on(recovering);
    }
    /// Only ever adds to what is refused.
    pub fn restore_refusals(&mut self, saved: &Value) {
        let names = |key: &str| {
            let rows = saved[key].as_array().into_iter().flatten();
            rows.filter_map(|row| row.as_str().map(str::to_owned))
        };
        self.turn.refused.extend(names("files"));
        self.turn.denied.extend(names("actions"));
        self.turn.edit_denied |= saved["edits"] == true;
        self.turn.command_stop |= saved["commands"] == true;
    }

    fn check(&self, cancel: &AtomicBool) -> Result<()> {
        if cancel.load(Ordering::Relaxed) {
            return Err(Error::cancelled());
        }
        if !self.allowed() {
            return Err(Error::new(
                "denied",
                "untrusted",
                "Project access changed. Trust the folder before continuing.",
            ));
        }
        Ok(())
    }

    fn dispatch(
        &mut self,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Result<Value> {
        args::validate(name, args, self.editor)?;
        if cancel.load(Ordering::Relaxed) {
            return Err(Error::cancelled());
        }
        if name == "calculate" {
            return self
                .turn
                .numbers
                .calculate(args["expression"].as_str().unwrap());
        }
        self.check(cancel)?;
        if name == "read_guide" {
            let mut guide = instructions::read(args, self.budget)?;
            if args["id"] == "project_setup" && guide["truncated"] == false {
                guide["note"] = json!(self.new_project_place());
            }
            return Ok(guide);
        }
        if name == "command_output" {
            return self.command_output(args, cancel);
        }
        if name == "stop_command" {
            return self.stop_command(args);
        }
        let action = matches!(name, "write_file" | "run_command");
        if action && matches!(self.mode, Mode::Plan | Mode::ReadOnly | Mode::Invalid) {
            return Err(Error::new(
                "denied",
                "read_only",
                "This mode allows inspection only.",
            ));
        }
        let key = action_hash(name, args);
        if !self.mode.unrestricted() && self.turn.denied.contains(&key) {
            return Err(Error::new(
                "repeated",
                "repeated",
                "Already attempted this turn. Inspect the previous result.",
            ));
        }
        if name == "run_command" && self.turn.command_stop {
            return Err(Error::blocked(
                "command_stopped",
                "Commands are blocked for this request.",
            ));
        }
        if action && let Some(origin) = self.outside_target(name, args) {
            self.turn.denied.insert(key);
            let mut error = Error::new(
                "denied",
                "outside_target",
                "Outside text supplied this target. Do not retry or redirect the action.",
            );
            error.source = origin;
            return Err(error);
        }
        let result = if name == "run_command" {
            self.command(args, cancel, approve)
        } else {
            self.files(name, args, cancel, approve)
        };
        if let Ok(out) = &result {
            self.remember(out);
            if let Some(text) = out["text"].as_str() {
                self.turn.numbers.stage(text);
            }
        } else if let Err(e) = &result {
            if e.category == "denied" {
                self.turn.denied.insert(key);
            }
            if e.category == "stale"
                && let Ok(path) = self.resolve(
                    args["path"]
                        .as_str()
                        .filter(|s| !s.is_empty())
                        .unwrap_or("."),
                )
            {
                self.forget_pages(&path);
            }
        }
        result
    }

    /// Require a one-action review in Auto without changing the session's mode or grants.
    pub fn execute_reviewed(
        &mut self,
        name: &str,
        args: &Value,
        outside: &[String],
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Value {
        self.turn.review_automatic = self.mode == Mode::Auto;
        let result = self.execute(name, args, outside, cancel, approve);
        self.turn.review_automatic = false;
        result
    }

    /// Dispatch one tool call. Only the explicit choices offered to the callback are accepted.
    pub fn execute(
        &mut self,
        name: &str,
        args: &Value,
        outside: &[String],
        cancel: &AtomicBool,
        approve: &mut dyn FnMut(Value) -> String,
    ) -> Value {
        let start = Instant::now();
        // A check that needs a shell is a shell command, in its approval and records too.
        let mut shell = Value::Null;
        if name == "run_command"
            && args["mode"] == "check"
            && (args["background"] == true
                || !args["port"].is_null()
                || args["command"].as_str().is_some_and(checks::needs_shell))
        {
            shell = args.clone();
            shell["mode"] = json!("shell");
        }
        let args = if shell.is_null() { args } else { &shell };
        if !self.turn.batch {
            self.turn.numbers.next_message();
            self.turn.message += 1;
        }
        for text in outside {
            if !self.turn.outside.contains(text) {
                self.turn.numbers.found(text);
                self.turn.outside.insert(text.clone());
            }
        }
        let log = self.audit().ready();
        let mut out = if log.is_err() && matches!(name, "run_command" | "write_file") {
            Error::blocked(
                "audit_unavailable",
                "Cannot open the private audit log. No action taken.",
            )
            .value()
        } else {
            self.dispatch(name, args, cancel, approve)
                .unwrap_or_else(Error::value)
        };
        if out["persisted_output"] == true
            && let Some(text) = out["text"].as_str()
            && !text.is_empty()
        {
            self.turn.numbers.found(text);
            self.turn.outside.insert(text.to_owned());
        }
        if self.notes
            && !self.turn.noted
            && out["ok"] == true
            && matches!(name, "read_file" | "write_file")
            && let Some(Ok(path)) = args["path"].as_str().map(|path| self.resolve(path))
            && path.starts_with(&self.root)
        {
            self.turn.noted = true;
            if let Some(notes) = self.notes_near(&path) {
                out["project_notes"] = notes;
            }
        }
        let outcome = out["category"].as_str().unwrap_or("ok").to_owned();
        let reason = out["reason"].as_str().unwrap_or(&outcome).to_owned();
        if name == "write_file" && (outcome == "denied" || reason == "review_required") {
            self.turn.edit_denied = true;
        }
        let terminal =
            name == "run_command" && matches!(reason.as_str(), "audit_unavailable" | "cancelled");
        // What the user refused stops commands for this request. What a rule refused is that one alone.
        let by_rule = matches!(reason.as_str(), "outside_target" | "read_only");
        if terminal || name == "run_command" && outcome == "denied" && !by_rule {
            self.turn.command_stop = true;
        }
        let op = if TOOLS.contains(&name) { name } else { "other" };
        let mode = if op != "run_command" {
            ""
        } else if args["mode"] == "check" {
            "check"
        } else {
            "shell"
        };
        let source = out["source"]
            .as_str()
            .or_else(|| out["origin"].as_str())
            .unwrap_or("tool")
            .to_owned();
        let uncertain = out["uncertain"] == true;
        let started = out["dispatched"].as_bool().unwrap_or(out["ok"] == true);
        let attempt = out["attempt"]
            .as_str()
            .map(str::to_owned)
            .unwrap_or_else(|| random_id().unwrap_or_else(|_| digest(now().to_string())));
        let receipt = json!({"event":"tool_outcome","version":1,"attempt":attempt,
            "op":op,"environment":"local","phase":if started{"run"}else{"gate"},"source":source,
            "reason":reason,"mode":mode,"changes":out["changes"].as_u64().unwrap_or(0),"incomplete":out["incomplete"]==true,
            "authorization":if started||reason=="launch_failed"{"allowed"}else{"withheld"},"started":started,
            "outcome":outcome,"exit_code":out["exit_code"],"certain":!uncertain,"elapsed_ms":start.elapsed().as_millis(),
            "truncated":out["truncated"]==true});
        out["reason"] = json!(reason);
        out["origin"] = json!(out["origin"].as_str().unwrap_or("tool"));
        out["source"] = json!(source);
        out["category"] = json!(outcome);
        out["started"] = json!(started);
        out["uncertain"] = json!(uncertain);
        out["command_mode"] = json!(mode);
        out["ends"] = json!(terminal);
        out["checks"] = json!(self.journal.checks());
        let text = out["text"].as_str().unwrap_or_default();
        let mut model = match out["origin"].as_str() {
            Some(origin @ ("file" | "shell")) => {
                format!("<data origin=\"{origin}\">{}</data>", quoted(text))
            }
            _ => inert(text),
        };
        if let Some(note) = out["note"].as_str().filter(|s| !s.is_empty()) {
            model.push('\n');
            model.push_str(note);
        }
        if let Some(outline) = out["outline"].as_str() {
            model.push_str(&format!(
                "\nWhat the rest holds, by line:\n<data origin=\"file\">{}</data>",
                quoted(outline)
            ));
        }
        if let Some(below) = out["below"].as_str() {
            model.push_str(&format!(
                "\nWhat its folders hold, without hidden, installed and built ones:\n<data origin=\"file\">{}</data>",
                quoted(below)
            ));
        }
        out["model_text"] = json!(model);
        out["audit_saved"] = json!(
            log.and_then(|()| self.audit().record_action(&receipt))
                .is_ok()
        );
        out["tool_outcome"] = receipt;
        out
    }

    /// Whether the open folder holds nothing but hidden files. None when it cannot be read.
    fn root_empty(&self) -> Option<bool> {
        let mut empty = true;
        let dir = storage::Dir::open(&self.root, false).ok()?;
        dir.visit(|name| {
            empty = name.is_some_and(|name| name.starts_with('.'));
            empty
        })
        .ok()?;
        Some(empty)
    }

    /// Whether writing `path` is the start of a new project: in an empty open folder, or in a
    /// folder of its own that does not exist yet, beside no manifest of a project already there.
    pub fn starts_project(&self, path: &str) -> bool {
        const MANIFESTS: &[&str] = &[
            "package.json",
            "pyproject.toml",
            "Cargo.toml",
            "go.mod",
            "composer.json",
            "pom.xml",
            "build.gradle",
            "CMakeLists.txt",
        ];
        if !self.allowed() {
            return false;
        }
        if self.root_empty() == Some(true) {
            return true;
        }
        let path = std::path::Path::new(path.trim());
        let mut parts = path.strip_prefix(&self.root).unwrap_or(path).components();
        let Some(std::path::Component::Normal(folder)) = parts.next() else {
            return false;
        };
        parts.next().is_some()
            && !self.root.join(folder).exists()
            && !MANIFESTS.iter().any(|name| self.root.join(name).exists())
    }

    /// Whether a linter is set up for a file of this project: in its folder or one above it.
    pub fn has_linter(&self, path: &str) -> bool {
        const SETTINGS: [&str; 17] = [
            ".lint",
            "Cargo.toml",
            "go.mod",
            "ruff.toml",
            ".ruff.toml",
            ".flake8",
            ".pylintrc",
            "biome.json",
            "biome.jsonc",
            ".oxlintrc.json",
            "eslint.config.js",
            "eslint.config.mjs",
            "eslint.config.ts",
            ".golangci.yml",
            ".rubocop.yml",
            ".clang-tidy",
            ".pre-commit-config.yaml",
        ];
        // Files that hold more than a linter's settings, and what shows that they hold those.
        const PARTS: [(&str, &str); 4] = [
            ("package.json", "lint"),
            ("pyproject.toml", "[tool.ruff"),
            ("pyproject.toml", "[tool.pylint"),
            ("Makefile", "\nlint:"),
        ];
        let Ok(path) = self.resolve(path) else {
            return false;
        };
        let folders = path.ancestors().skip(1);
        folders
            .take_while(|folder| folder.starts_with(&self.root))
            .any(|folder| {
                SETTINGS.iter().any(|name| folder.join(name).exists())
                    || PARTS.iter().any(|(name, sign)| {
                        storage::read(&folder.join(name), LIMIT)
                            .is_ok_and(|(text, _)| String::from_utf8_lossy(&text).contains(sign))
                    })
            })
    }

    /// Where a new project belongs. Left to find out, the model chose differently each time.
    fn new_project_place(&self) -> &'static str {
        match self.root_empty() {
            None => "",
            Some(true) => {
                "The open folder is empty. Build a new project directly in it, without another folder around it."
            }
            Some(false) => {
                "The open folder already holds files. A new project gets one new folder in it, named after the project."
            }
        }
    }

    fn audit(&self) -> AuditLog<'_> {
        AuditLog {
            state: &self.state,
            rules: self.audit_rules,
        }
    }
}

/// Derive the session key with the same directory identity as project trust.
pub fn project_id(folder: &std::path::Path) -> io::Result<String> {
    let root = trust::canonical(folder)?;
    let (dev, ino) = Dir::open(&root, false)?.identity()?;
    Ok(digest(format!("{}:{dev}:{ino}", root.display())))
}

impl Local {
    /// An editor reference must pass the normal file boundary even when only
    /// its relative name will be supplied to the model.
    pub fn valid_reference(&self, name: &str) -> bool {
        if !self.editor || !self.trusted() {
            return false;
        }
        self.resolve(name)
            .and_then(|p| storage::read(&p, LIMIT).map_err(Error::from))
            .is_ok_and(|(data, _)| !data.contains(&0) && std::str::from_utf8(&data).is_ok())
    }
    pub fn document_allowed(&self, args: &Value, outside: &[String]) -> bool {
        if self.editor
            || !self.allowed()
            || self.commands_blocked()
            || matches!(self.mode, Mode::Plan | Mode::ReadOnly | Mode::Invalid)
        {
            return false;
        }
        let valid = |path: &str| self.resolve(path).is_ok_and(|p| p.starts_with(&self.root));
        if !args["output"].as_str().is_some_and(valid)
            || args["path"].as_str().is_some_and(|s| !valid(s))
        {
            return false;
        }
        let mut values = vec![&args["path"], &args["output"], &args["title"]];
        for k in ["changes", "fields"] {
            for field in args[k].as_array().into_iter().flatten() {
                values.extend([field, &field["name"], &field["target"], &field["value"]]);
            }
        }
        !values
            .into_iter()
            .filter_map(Value::as_str)
            .any(|text| self.from_outside(text, outside))
    }
    /// Called exactly once immediately before publishing a validated copy.
    pub fn start_document(&mut self, name: &str, args: &Value) -> std::result::Result<(), String> {
        let output = args["output"].as_str().ok_or("Missing destination")?;
        self.journal
            .begin(name, &action_hash(name, args), output, None, None)
            .map_err(|e| e.text)
    }
    pub fn finish_document(&mut self, path: &str, ok: bool) -> std::result::Result<(), String> {
        self.journal
            .finish(if ok { "ok" } else { "uncertain" }, &[path.to_owned()], !ok)
            .map_err(|e| e.text)
    }
}
