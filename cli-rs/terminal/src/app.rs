#[path = "pending.rs"]
mod pending;
use crate::{
    callers,
    draft::{Draft, large, media_path},
    field,
    history::{History, Role, timing},
    input::{Recall, ptt_key, session_title},
    menu::{Action, Config, Picker, SETTING},
    platform::{self, Local, Tasks},
    status::{MODES, mode},
    text::{clean, credential, masked},
};
use crossterm::event::{KeyCode as K, KeyEvent, KeyEventKind, KeyModifiers as M};
use jarvis_contracts::words;
use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    ops::Range,
    sync::mpsc::Sender,
    time::{Duration, Instant},
};

/// The commands in the order the menu offers them, with what each does.
const COMMANDS: [(&str, &str); 16] = {
    let names: [&str; 16] = jarvis_contracts::COMMANDS.at("cli").list();
    let mut commands = [("", ""); 16];
    let mut at = 0;
    while at < commands.len() {
        let about = jarvis_contracts::COMMANDS.at("about").at(names[at]);
        commands[at] = (names[at], about.words());
        at += 1;
    }
    commands
};

fn commands(data: &Value) -> Vec<(String, String)> {
    let mut commands = vec![];
    for entry in data["slash_commands"].as_array().into_iter().flatten() {
        let name = entry
            .as_str()
            .or_else(|| entry[0].as_str())
            .or_else(|| entry["name"].as_str())
            .or_else(|| entry["command"].as_str())
            .unwrap_or("");
        if name.is_empty() {
            continue;
        }
        let name = format!("/{}", clean(name).trim_start_matches('/'));
        let hint = entry[1]
            .as_str()
            .or_else(|| entry["description"].as_str())
            .or_else(|| {
                COMMANDS
                    .iter()
                    .find(|(cmd, _)| *cmd == name)
                    .map(|(_, hint)| *hint)
            })
            .unwrap_or_default();
        commands.push((name, clean(hint)));
    }
    if commands.is_empty() {
        commands = COMMANDS
            .iter()
            .map(|&(a, b)| (a.into(), b.into()))
            .collect();
    }
    for &(name, desc) in &COMMANDS {
        if matches!(name, "/help" | "/config" | "/options") && !commands.iter().any(|p| p.0 == name)
        {
            commands.push((name.into(), desc.into()));
        }
    }
    if data["no_voice"] == true {
        commands.retain(|(name, _)| name != "/wake");
    }
    commands
}

pub(crate) fn initial(data: &Value) -> Value {
    let mut state = json!({"model":"Jarvis","mode":"ask","effort":"high","time_format":"12h","number_format":"comma","voice":"off","while_working":"steer"});
    merge(&mut state, data);
    state
}

fn merge(data: &mut Value, event: &Value) {
    for (k, v) in event.as_object().into_iter().flatten() {
        if matches!(k.as_str(), "type" | "history" | "plan" | "input_history") {
            continue;
        }
        data[k] = match (k.as_str(), v) {
            ("voice", Value::Bool(on)) => json!(if *on { "on" } else { "off" }),
            (_, Value::String(s)) => Value::String(clean(s)),
            _ => v.clone(),
        };
    }
    if event["monitor_resources"] == false {
        data["resources"] = Value::Null;
    }
    const FOLLOWUPS: [&str; 2] = jarvis_contracts::CHOICES.at("while_working").names();
    if let Some(setting) = event["followups"]
        .as_str()
        .filter(|s| FOLLOWUPS.contains(s))
    {
        data["while_working"] = json!(setting);
    }
}
/// A command that only opens a screen says nothing in the conversation, as in Claude Code.
fn opens_panel(text: &str) -> bool {
    matches!(text, "/config" | "/options" | "/status" | "/usage")
}
fn help_entries(data: &Value) -> Vec<(String, String)> {
    let mut lines = vec![("Commands".into(), String::new())];
    lines.extend(commands(data));
    lines.push(("Permissions".into(), String::new()));
    for (mode, label, desc) in MODES {
        let detail = match mode {
            "ask" => "Simple reads run automatically. Approve edits and most commands.",
            "auto_edit" => {
                "Edits and simple file commands run in approved folders. Other commands need permission unless approved for this session."
            }
            "plan" => "Research and propose steps. Switch modes to edit or run commands.",
            "yolo" => {
                "Local edits and commands run without prompts. Duplicate actions are skipped."
            }
            "yolofr" => {
                "Local actions can run without prompts, including repeats and instructions from websites. Remote permissions stay unchanged."
            }
            "read_only" => {
                "Inspect files without editing or running commands. This mode stays locked."
            }
            _ => desc,
        };
        lines.push((label.into(), detail.into()));
    }
    if data["plain"] == true {
        lines.push(("Input".into(), String::new()));
        lines.push((
            "ENTER".into(),
            "Send a line. Type a number to choose an item or 0 to cancel.".into(),
        ));
        return lines;
    }
    lines.push(("Keys".into(), String::new()));
    lines.push((
        "ENTER".into(),
        "Send · ALT+ENTER, SHIFT+ENTER or \\+ENTER for a new line".into(),
    ));
    lines.push((
        "TAB".into(),
        "Complete a command or @file · ESC dismisses suggestions".into(),
    ));
    lines.push((
        "↑↓".into(),
        "Recall previous input or move through suggestions".into(),
    ));
    if mode(data) != 5 {
        lines.push(("SHIFT+TAB".into(), "Cycle permissions".into()));
    }
    if data["no_voice"] != true {
        lines.push((ptt_key(data).label, "Start or stop dictation".into()));
    }
    let paste = if data["attachments"] == false {
        "Paste text"
    } else {
        "Paste text, an image or a video"
    };
    lines.push(("CTRL+V".into(), paste.into()));
    lines.push(("CTRL+O".into(), "Toggle tool details".into()));
    lines.push(("!cmd".into(), "Run a shell command".into()));
    lines.push((
        "PGUP / PGDN".into(),
        "Scroll · CTRL+END returns to the latest reply".into(),
    ));
    lines.push((
        "Drag".into(),
        "Copy a selection · Hold SHIFT to use terminal selection".into(),
    ));
    lines.push((
        "CTRL+C".into(),
        "Clear the draft or press twice to exit".into(),
    ));
    lines.push(("While working".into(), String::new()));
    lines.push(("ENTER".into(), field(data, "while_working").into()));
    lines.push((
        "CTRL+S / CTRL+Q".into(),
        "Steer or queue · Up takes waiting messages back".into(),
    ));
    lines.push((
        "CTRL+ENTER".into(),
        "Send now · CTRL+X CTRL+S also works".into(),
    ));
    lines.push(("ESC".into(), "Cancel the current turn".into()));
    lines
}

pub(crate) fn help(data: &Value) -> String {
    help_entries(data)
        .into_iter()
        .map(|(key, detail)| {
            if detail.is_empty() {
                key
            } else {
                format!("{key}  {detail}")
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
}

pub(crate) enum Panel {
    Choice(Picker),
    Settings(Config),
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum BusySlash {
    ImmediateUi,
    ImmediateWorker,
    QueueAfterTurn,
    Unknown,
}

fn busy_slash_kind(text: &str) -> BusySlash {
    let cmd = text.split_whitespace().next().unwrap_or("");
    match cmd {
        "/help" | "/config" | "/options" | "/exit" | "/quit" => BusySlash::ImmediateUi,
        "/rename" if text.trim() == "/rename" => BusySlash::ImmediateUi,
        "/status" | "/usage" | "/context" | "/tasks" | "/effort" | "/rename" | "/wake"
        | "/spotify" => BusySlash::ImmediateWorker,
        "/clear" | "/resume" | "/compact" | "/model" => BusySlash::QueueAfterTurn,
        _ => BusySlash::Unknown,
    }
}

#[derive(Clone, Copy, PartialEq)]
pub(crate) enum Status {
    Done,
    Active,
    Waiting,
}
pub(crate) struct Task {
    pub status: Status,
    pub text: String,
}
impl Task {
    /// The list a saved conversation left unfinished.
    fn open(entries: &Value) -> Vec<Self> {
        let mut plan = Self::all(entries);
        if plan.iter().all(|t| t.status == Status::Done) {
            plan.clear();
        }
        plan
    }
    fn all(entries: &Value) -> Vec<Self> {
        let entries = entries.as_array().into_iter().flatten();
        entries
            .map(|entry| Self {
                status: match field(entry, "status") {
                    "completed" => Status::Done,
                    "in_progress" => Status::Active,
                    _ => Status::Waiting,
                },
                text: masked(field(entry, "content"))
                    .split_whitespace()
                    .collect::<Vec<_>>()
                    .join(" "),
            })
            .collect()
    }
    pub fn line(&self) -> String {
        let mark = match self.status {
            Status::Done => "✓",
            Status::Active => "■",
            Status::Waiting => "□",
        };
        format!("{mark} {}", self.text)
    }
}

pub(crate) struct Busy {
    pub start: Instant,
    pub changed: Instant,
    pub cancelled: bool,
    pub chars: usize,
    estimated_tokens: Option<u64>,
    /// Tokens of this request's finished replies. The estimate covers the current one.
    earlier_tokens: u64,
    pub steps: usize,
    pub phase: &'static str,
    /// The command that Jarvis waits for: since when, and the newest line it printed.
    pub command: Option<(Instant, String)>,
    /// Why the last call failed and when the next try starts, with its number and the limit.
    pub retry: Option<(String, Instant, u64, u64)>,
    first: Option<Instant>,
}
impl Busy {
    fn new() -> Self {
        Self {
            start: Instant::now(),
            changed: Instant::now(),
            cancelled: false,
            chars: 0,
            estimated_tokens: None,
            earlier_tokens: 0,
            steps: 0,
            phase: "Thinking",
            command: None,
            retry: None,
            first: None,
        }
    }
    pub fn rate(&self) -> Option<f64> {
        let seconds = self.first?.elapsed().as_secs_f64();
        (seconds >= 0.2 && self.chars >= 4).then_some(self.chars as f64 / 4. / seconds)
    }
    fn tokens(&self) -> u64 {
        self.earlier_tokens
            + self
                .estimated_tokens
                .unwrap_or(self.chars.div_ceil(4) as u64)
    }
    pub fn details(&self) -> String {
        let seconds = self.start.elapsed().as_secs();
        let mut parts = vec![words::duration(seconds)];
        let quiet = self.changed.elapsed().as_secs();
        // A summary arrives in one piece, so a quiet spell there is no sign of trouble.
        if quiet >= if self.phase == "Compacting" { 60 } else { 10 } {
            parts.push(format!("no update for {}", words::duration(quiet)));
        }
        if self.steps > 0 {
            parts.push(format!(
                "{} call{}",
                self.steps,
                if self.steps == 1 { "" } else { "s" }
            ));
        }
        let tokens = self.tokens();
        if tokens > 0 {
            parts.push(format!("{} tokens", crate::grouped(tokens)));
        }
        if quiet < 10
            && let Some(rate) = self.rate()
        {
            parts.push(words::speed(rate));
        }
        parts.join(" · ")
    }
}

pub(crate) struct App {
    pub plan: Vec<Task>,
    /// Whether the list changed since it was last left in the conversation.
    planned: bool,
    pub data: Value,
    pub awaiting_trust: bool,
    pub history: History,
    pub draft: Draft,
    pub busy: Option<Busy>,
    pub panel: Option<Panel>,
    model_config: Option<Config>,
    pub hint: Option<(String, Instant)>,
    pub exiting: Option<Instant>,
    pub done: bool,
    pub fresh: bool,
    pub tasks: Tasks,
    pub suggestions: Vec<(String, String)>,
    pub selected: usize,
    pub pointer: crate::view::Pointer,
    pub frame_id: u64,
    pending: pending::Queue,
    tx: Sender<Value>,
    pastes: usize,
    media: usize,
    recall: Recall,
    /// The request Jarvis is working on, in case it comes back.
    sent: Option<Draft>,
    pub renaming: bool,
    token: Option<Range<usize>>,
    dismissed: bool,
    chord: Option<Instant>,
    commands: Vec<(String, String)>,
    loading: VecDeque<&'static str>,
}

impl App {
    pub fn new(initial_data: Value, tx: Sender<Value>) -> Self {
        let data = initial(&initial_data);
        let mut history = History::default();
        history.load(&initial_data["history"]);
        if let Some(text) = initial_data["notice"].as_str() {
            history.push(Role::Notice, text);
        }
        Self {
            plan: Task::open(&initial_data["plan"]),
            planned: false,
            commands: commands(&data),
            awaiting_trust: data["trusted"] == false,
            data,
            history,
            draft: Draft::default(),
            busy: None,
            panel: None,
            model_config: None,
            hint: None,
            exiting: None,
            done: false,
            fresh: false,
            tasks: Tasks::default(),
            suggestions: vec![],
            selected: 0,
            pointer: crate::view::Pointer::default(),
            frame_id: 0,
            pending: pending::Queue::default(),
            tx,
            pastes: 0,
            media: 0,
            recall: Recall::new(&initial_data),
            sent: None,
            renaming: false,
            token: None,
            dismissed: false,
            chord: None,
            loading: VecDeque::new(),
        }
    }

    pub fn send(&mut self, event: Value) {
        if self.tx.send(event).is_err() {
            self.done = true;
        }
    }
    pub fn remember(&mut self, draft: Draft) {
        if !self.done
            && let Some(event) = self.recall.accept(draft)
        {
            self.send(event);
        }
    }
    pub fn quit(&mut self) {
        self.send(json!({"type":"exit"}));
        self.done = true;
    }
    pub fn say(&mut self, msg: &str) {
        self.hint = Some((clean(msg), Instant::now() + Duration::from_secs(3)));
    }
    pub fn expire(&mut self) -> bool {
        let now = Instant::now();
        let hint = self.hint.as_ref().is_some_and(|h| h.1 <= now);
        if hint {
            self.hint = None;
        }
        let clear = self.exiting.is_some_and(|t| t <= now);
        if clear {
            self.exiting = None;
        }
        hint || clear
    }
    pub fn approval(&self) -> bool {
        matches!(&self.panel,Some(Panel::Choice(p)) if p.approval())
    }
    fn begin(&mut self) -> &mut Busy {
        if self.busy.is_none() {
            self.history.end_group();
        }
        self.busy.get_or_insert_with(Busy::new)
    }
    /// The list leaves the screen with the work, so it stays in the conversation above the reply.
    fn keep_tasks(&mut self) {
        if !std::mem::take(&mut self.planned) || self.plan.is_empty() {
            return;
        }
        let done = self.plan.iter().filter(|t| t.status == Status::Done);
        let (done, all) = (done.count(), self.plan.len());
        let input = if done == all {
            String::new()
        } else {
            format!("{done} of {all} done")
        };
        let rows: Vec<_> = self
            .plan
            .iter()
            .map(|t| json!([null, " ", t.line()]))
            .collect();
        let fold = rows.len();
        self.history.activity(
            &json!({"label":"Tasks","input":input,"outcome":"ok","rows":rows,"fold":fold}),
        );
    }
    fn finish(&mut self) {
        // A finished list has done its job. An unfinished one stays for the next request.
        if self.plan.iter().all(|t| t.status == Status::Done) {
            self.plan.clear();
        }
        self.dismissed |= self.busy.as_ref().is_some_and(|b| b.cancelled);
        self.busy = None;
        if self.approval() {
            self.panel = None;
        }
        self.suggest();
    }
    pub fn receive(&mut self, event: Value) {
        let text = field(&event, "text");
        let kind = field(&event, "type");
        if matches!(kind, "error" | "notice" | "answer") || event["busy"] == false {
            self.model_config = None;
        }
        if kind != "status"
            && event["session_id"].is_string()
            && event["session_id"] != self.data["session_id"]
        {
            return;
        }
        match kind {
            "job" => self.job(&event),
            "pending" => self.snapshot(&event),
            "exit" => self.done = true,
            "status" => {
                if let Some(saved) = event["setting_saved"].as_str() {
                    self.say(&format!("Saved · {saved}"));
                }
                if let Some(name) = event["model_selected"].as_str() {
                    self.say(&format!("Selected · {name}"));
                }
                let replace = event["history"].is_array();
                let new_id = event["session_id"].is_string()
                    && !field(&self.data, "session_id").is_empty()
                    && event["session_id"] != self.data["session_id"];
                if replace || new_id {
                    self.history.load(&event["history"]);
                    self.plan = Task::open(&event["plan"]);
                    if new_id {
                        self.clear_pending();
                    }
                    if self.renaming {
                        self.renaming = false;
                        self.draft = Draft::default();
                    }
                    self.finish();
                    self.pointer = Default::default();
                    self.panel = None;
                }
                if event["busy"] == true {
                    self.begin();
                }
                if event["busy"] == false && self.busy.is_some() {
                    if self.busy.as_ref().is_some_and(|b| b.cancelled) {
                        self.history.interrupt();
                    } else {
                        self.history.commit("", String::new());
                    }
                    self.finish();
                }
                if event["usage"].is_object() || event["usage_text"].is_string() {
                    self.loading.retain(|s| *s != "/usage");
                    self.data["usage_text"] = Value::Null;
                }
                if event["status_text"].is_string()
                    || (event["background"] != true
                        && event["usage"].is_null()
                        && event["usage_text"].is_null())
                {
                    self.loading.retain(|s| *s != "/status");
                }
                let project_changed = ["trusted", "folder"]
                    .iter()
                    .any(|&key| !event[key].is_null() && event[key] != self.data[key]);
                merge(&mut self.data, &event);
                self.history.numbers = field(&self.data, "number_format").into();
                if event["trusted"] == true {
                    self.awaiting_trust = false;
                }
                let commands_changed =
                    !event["slash_commands"].is_null() || !event["no_voice"].is_null();
                if commands_changed {
                    self.commands = commands(&self.data);
                }
                if project_changed || commands_changed {
                    self.suggest();
                }
            }
            "approval" | "picker" => {
                let mut picker = Picker::request(&event);
                if kind == "picker"
                    && (self.model_config.is_some() || picker.title.eq_ignore_ascii_case("model"))
                {
                    picker.current = picker
                        .choices
                        .iter()
                        .position(|s| s == field(&self.data, "model"));
                    if event["selected"].is_null()
                        && let Some(i) = picker.current
                    {
                        picker.selected = i;
                    }
                }
                if picker.approval() {
                    self.history.end_group();
                }

                if self.approval() || picker.choices.is_empty() {
                    if let Action::Reply(reply) = picker.decline() {
                        self.send(reply);
                    }
                } else {
                    self.fresh = picker.approval();
                    self.panel = Some(Panel::Choice(picker));
                    self.pointer = Default::default();
                }
            }
            "delta"
                if event["accepted"] == true
                    && !self.busy.as_ref().is_some_and(|b| b.cancelled) =>
            {
                let b = self.begin();
                b.changed = Instant::now();
                b.phase = "Replying";
                b.first.get_or_insert(b.changed);
                b.chars += text.chars().count();
                self.history.delta(text);
            }
            "project" => {
                for key in ["branch", "ci", "revision", "declarations", "tests"] {
                    if key == "tests" && self.data["local_tests"] == true {
                        continue;
                    }
                    self.data[key] = json!(clean(field(&event, key)));
                }
            }
            "plan" => {
                self.plan = Task::all(&event["entries"]);
                self.planned = true;
            }
            "progress" | "tool_start" => {
                let b = self.begin();
                b.changed = Instant::now();
                if let Some(tokens) = event["estimated_tokens"].as_u64() {
                    b.estimated_tokens = Some(tokens);
                } else if event["phase"] == "generating" {
                    b.earlier_tokens = b.tokens();
                    b.estimated_tokens = None;
                    b.first = None;
                    b.chars = 0;
                }
                b.retry = (event["phase"] == "retrying").then(|| {
                    let count = |key: &str| event[key].as_u64().unwrap_or(0);
                    let wait = Duration::from_millis(count("wait_ms"));
                    let reason = clean(field(&event, "reason"));
                    (reason, b.changed + wait, count("attempt"), count("limit"))
                });
                b.phase = match field(&event, "phase") {
                    "checking" => "Checking the answer",
                    "compacting" => "Compacting",
                    "stopping" => "Stopping",
                    "generating" => "Thinking",
                    _ if kind == "tool_start" || event["phase"] == "tool" => {
                        match field(&event, "name") {
                            "read_file" => "Reading files",
                            "search_files" => "Searching files",
                            "list_files" => "Looking through folders",
                            _ => "Running a tool",
                        }
                    }
                    _ => "Working",
                };
                let waits = matches!(field(&event, "name"), "run_command" | "command_output");
                b.command = waits.then(|| {
                    let since = b.command.take().map_or(b.changed, |(since, _)| since);
                    (since, clean(field(&event, "line")))
                });
            }
            "compacted" => self.history.compacted(field(&event, "summary")),
            "tool" => {
                let b = self.begin();
                b.changed = Instant::now();
                b.steps += 1;
                b.phase = "Working";
                b.command = None;
                // The answer shows a typed command's output, the task list shows itself, and
                // loading more tools is not work the user asked about.
                let ok = event["outcome"] == "ok";
                let quiet = match field(&event, "name") {
                    "todo_write" => ok || event["reason"] == "duplicate",
                    "use_tools" => ok,
                    _ => false,
                };
                if event["direct"] != true && !quiet {
                    self.history.activity(&event);
                }
            }
            "message" => {
                self.begin().changed = Instant::now();
                self.history.push(Role::Reply, text);
            }
            "answer" | "error" | "notice" if self.busy.is_none() && !self.loading.is_empty() => {
                let cmd = self.loading.pop_front().unwrap();
                let key = if cmd == "/status" {
                    "status_text"
                } else {
                    "usage_text"
                };
                self.data[key] = Value::String(clean(text));
                if !matches!(self.panel, Some(Panel::Settings(_))) && kind == "error" {
                    self.history.push(Role::Error, text);
                }
            }
            "answer" => {
                let stats = if let Some(b) = &self.busy {
                    if b.cancelled || event["cancelled"] == true {
                        self.dismissed = true;
                        if event["restore"] == true
                            && !self.renaming
                            && let Some(sent) = self.sent.take()
                        {
                            // Nothing came of it, so it is a draft again, above any newer one.
                            self.history.take_back();
                            self.draft.precede(sent);
                            self.finish();
                            self.edited();
                            self.suggestions.clear();
                            return;
                        }
                        if !text.is_empty() {
                            self.history.commit(text, String::new());
                            self.history
                                .push(Role::Aside, "Interrupted · partial reply");
                        } else {
                            self.history.interrupt();
                        }
                        self.finish();
                        return;
                    }
                    timing(&event, b.start.elapsed(), b.rate())
                } else {
                    clean(field(&event, "timing"))
                };
                self.keep_tasks();
                if event["literal"] == true {
                    self.history.output(text, stats);
                } else {
                    self.history.commit(text, stats);
                }
                self.finish();
                if event["literal"] != true
                    && event["cancelled"] != true
                    && self.panel.is_none()
                    && self.draft.text.is_empty()
                    && !self.awaiting_trust
                    && callers::heard(&self.data).is_none()
                    && let Some(picker) = Picker::clarification(text)
                {
                    self.panel = Some(Panel::Choice(picker));
                }
            }
            // Routine news, not something to act on.
            "notice" if event["summary"].is_string() => {
                self.history.compacted(field(&event, "summary"));
            }
            "notice" if event["quiet"] == true => {
                self.history.push(Role::Info, &format!("✻ {text}"));
            }
            "notice" => self.history.push(Role::Notice, text),
            "error" => {
                if self.history.streaming() {
                    self.history.interrupt();
                }
                self.keep_tasks();
                self.history.push(Role::Error, text);
                self.finish();
            }
            "dictation" => {
                if !self.draft.text.is_empty() && !self.draft.text.ends_with(char::is_whitespace) {
                    self.draft.insert(" ");
                }
                self.draft.insert(&clean(text));
                self.edited();
            }
            "shell_output" => self.history.output(text, String::new()),
            "accepted" => {
                let id = event["id"].as_str();
                let queue = &mut self.pending;
                let item = if let Some(i) = queue
                    .items
                    .iter()
                    .position(|p| id.map_or_else(|| p.draft.expand() == text, |id| p.id == id))
                {
                    Some(queue.items.remove(i))
                } else {
                    let i = queue.left.iter().position(|p| Some(p.id.as_str()) == id);
                    // Taken back a moment too late: it was sent, so the box must not send it again.
                    if i.is_some() && self.draft.expand() == text {
                        self.draft = Draft::default();
                    }
                    i.map(|i| queue.left.remove(i))
                };
                if let Some(pending::Pending { draft, .. }) = item {
                    let shown = masked(text);
                    let label = if shown == text {
                        draft.text.trim()
                    } else {
                        &shown
                    };
                    if text.starts_with(['/', '!']) {
                        self.history.push(Role::Command, label);
                    } else {
                        self.history.push(Role::Question, label);
                        // More than one message now belongs to the request.
                        let first = self.busy.is_none();
                        self.sent = first.then(|| draft.clone());
                    }
                    self.remember(draft);
                } else {
                    // Voice input has no corresponding editor draft.
                    self.history.push(Role::Question, &masked(text));
                    let mut draft = Draft::default();
                    draft.insert(&clean(text));
                    self.sent = self.busy.is_none().then_some(draft);
                }
            }
            _ => {}
        }
    }

    pub fn local(&mut self, event: Local) {
        match event {
            Local::Files(dir, items) => {
                if dir == field(&self.data, "folder") {
                    self.tasks.files = items;
                    self.suggest();
                }
            }
            Local::Notice(msg) => self.say(&msg),
            _ if callers::heard(&self.data).is_some() => {}
            _ if self.panel.is_some() => {}
            Local::Text(s) => self.paste(&s),
            Local::Media(source, video, size) => self.attach(source, video, size),
        }
    }
    fn attach(&mut self, source: Value, video: bool, size: usize) {
        if self.renaming {
            self.say("Enter a text name.");
            return;
        }
        if self.data["attachments"] == false {
            if let Some(path) = source["path"].as_str() {
                self.paste(path);
            } else {
                self.say("Media attachments are unavailable in this session.");
            }
            return;
        }
        if let Err(msg) = self.draft.attach(source, video, size, &mut self.media) {
            self.say(msg);
        } else {
            self.edited();
        }
    }
    pub fn paste(&mut self, s: &str) {
        if callers::heard(&self.data).is_some() {
            return;
        }
        if let Some(Panel::Choice(picker)) = &mut self.panel
            && picker.type_answer(s)
        {
            return;
        }
        if self.panel.is_some() || self.awaiting_trust {
            return;
        }
        if self.renaming && !large(s) {
            self.draft.insert(&session_title(s));
            self.edited();
        } else if !self.renaming
            && self.data["attachments"] != false
            && let Some((path, video)) = media_path(s)
        {
            self.attach(path, video, 0);
        } else {
            self.draft.paste(s, &mut self.pastes);
            self.edited();
        }
    }
    pub fn edited(&mut self) {
        self.dismissed = false;
        self.recall.edited();
        self.exiting = None;
        self.hint = None;
        self.pointer = Default::default();
        self.suggest();
    }
    fn suggest(&mut self) {
        self.suggestions.clear();
        self.selected = 0;
        if self.dismissed || self.renaming {
            return;
        }
        self.token = self.draft.token();
        let Some(token) = &self.token else {
            return;
        };
        let needle = self.draft.text[token.clone()].to_lowercase();
        if needle.starts_with('/') {
            self.suggestions = self
                .commands
                .iter()
                .filter(|(name, _)| name.contains(&needle[1..]))
                .cloned()
                .collect();
            self.suggestions
                .sort_by_key(|(name, _)| !name.starts_with(&needle));
        } else if self.busy.is_none()
            && self.data["trusted"] != false
            && !field(&self.data, "folder").is_empty()
        {
            self.tasks.complete(field(&self.data, "folder"));
            self.suggestions = self
                .tasks
                .files
                .iter()
                .filter(|s| s.to_lowercase().contains(&needle[1..]))
                .take(25)
                .map(|s| (format!("@{s}"), String::new()))
                .collect();
        }
    }
    pub fn complete(&mut self, space: bool) {
        if let (Some(token), Some((name, _))) =
            (self.token.take(), self.suggestions.get(self.selected))
        {
            self.recall.edited();
            self.draft.replace(token, name);
            self.pointer = Default::default();
            if space {
                self.draft.insert(" ");
            }
            self.suggestions.clear();
            self.selected = 0;
        }
    }
    fn fetch(&mut self, cmd: &'static str) {
        if self.loading.contains(&cmd) {
            return;
        }
        if cmd == "/usage" {
            self.data["usage_text"] = Value::Null;
            self.data["usage"] = Value::Null;
        } else {
            self.data["status_text"] = Value::Null;
        }
        self.loading.push_back(cmd);
        let kind = if self.busy.is_some() {
            "busy_slash"
        } else {
            "submit"
        };
        self.send(json!({"type":kind,"text":cmd}));
    }
    pub fn act(&mut self, action: Action) {
        match action {
            Action::Stay => return,
            Action::Fetch(cmd) => {
                self.fetch(cmd);
                return;
            }
            Action::Reply(reply) => {
                let restore = reply["type"] == "choice" && reply["choice"].is_null();
                if reply["type"] == "choice"
                    && let Some(config) = self.model_config.take()
                    && restore
                {
                    self.panel = Some(Panel::Settings(config));
                    self.pointer = Default::default();
                    self.send(reply);
                    return;
                }
                self.send(reply);
            }
            Action::Answer(answer) => {
                let Some(Panel::Choice(picker)) = &mut self.panel else {
                    return;
                };
                let Some(text) = picker.advance(answer) else {
                    return;
                };
                self.panel = None;
                self.pointer = Default::default();
                self.draft.insert(&text);
                self.submit();
                return;
            }
            Action::Submit(cmd) => {
                if self.busy.is_some() {
                    if busy_slash_kind(&cmd) == BusySlash::QueueAfterTurn {
                        let mut queued = Draft::default();
                        queued.insert(&cmd);
                        self.enqueue(queued, "queue", false);
                        self.say(&format!("Queued {cmd} for after this turn."));
                    } else {
                        self.send(json!({"type":"busy_slash","text":cmd}));
                    }
                } else {
                    if cmd == "/model"
                        && let Some(Panel::Settings(config)) = self.panel.take()
                    {
                        self.model_config = Some(config);
                    }
                    if cmd.split_whitespace().next() == Some("/compact") {
                        self.begin();
                    }
                    let kind = if cmd.starts_with(SETTING) {
                        "setting"
                    } else {
                        "submit"
                    };
                    self.send(json!({"type":kind,"text":cmd}));
                }
            }
            Action::Close => {}
        }
        self.panel = None;
        self.pointer = Default::default();
    }
    fn rename(&mut self, cancel: bool) {
        self.renaming = false;
        if !cancel && !session_title(&self.draft.expand()).is_empty() {
            // Keep paste ownership so a shortened title cannot accidentally
            // make a large paste eligible for persistent input history.
            self.draft.replace(0..0, "/rename ");
            if self.busy.is_some() {
                self.busy_slash();
            } else {
                self.submit();
            }
        } else {
            self.draft = Draft::default();
            self.edited();
        }
    }
    fn submit(&mut self) {
        self.complete(false);
        let mut text = self.draft.expand();
        let attached = self.draft.has_media();
        if attached && self.data["vision"] == false {
            self.say("This model cannot read images. Choose another model.");
            return;
        }
        if attached && text.starts_with(['/', '!']) {
            self.say("Send attachments with a chat message.");
            return;
        }
        if (text.is_empty() && !attached) || text.trim() == "!" {
            return;
        }
        if text == "/rename" {
            self.renaming = true;
            self.draft = Draft::default();
            self.edited();
            return;
        }
        if let Some(arg) = text
            .strip_prefix("/rename")
            .and_then(|arg| arg.strip_prefix(char::is_whitespace))
        {
            let title = session_title(arg);
            if title.is_empty() {
                self.say("Enter a session name.");
                return;
            }
            text = format!("/rename {title}");
        }
        let draft = std::mem::take(&mut self.draft);
        let sanitized = masked(&text);
        let shown = if text.starts_with('/') && busy_slash_kind(&text) == BusySlash::Unknown {
            "/…"
        } else if sanitized == text && !text.starts_with("/rename ") {
            draft.text.trim()
        } else {
            sanitized.as_str()
        };
        self.edited();
        self.history.follow();
        let slash = text.starts_with('/');
        if !opens_panel(&text) {
            self.history.push(
                if slash || text.starts_with('!') {
                    Role::Command
                } else {
                    Role::Question
                },
                shown,
            );
        }
        match text.as_str() {
            "/help" => {
                self.history.show_help(help_entries(&self.data));
            }
            "/config" | "/options" => self.panel = Some(Panel::Settings(Config::new(1))),
            "/status" | "/usage" => {
                let tab = if text == "/status" { 0 } else { 2 };
                self.panel = Some(Panel::Settings(Config::new(tab)));
                self.fetch(if tab == 0 { "/status" } else { "/usage" });
            }
            "/exit" => self.quit(),
            _ => {
                self.sent = (!slash && !text.starts_with('!')).then(|| draft.clone());
                if !slash {
                    self.begin();
                } else if text.split_whitespace().next() == Some("/compact") {
                    self.begin().phase = "Compacting";
                }
                let mut event = draft.message("submit");
                event["text"] = json!(text);
                self.send(event);
            }
        }
        self.remember(draft);
    }
    fn busy_slash(&mut self) -> bool {
        self.complete(false);
        let mut text = self.draft.expand();
        if !text.starts_with('/') {
            return false;
        }
        if self.draft.has_media() {
            self.say("Send attachments with a chat message.");
            return true;
        }
        if text == "/rename" {
            self.renaming = true;
            self.draft = Draft::default();
            self.edited();
            return true;
        }
        if let Some(arg) = text
            .strip_prefix("/rename")
            .and_then(|arg| arg.strip_prefix(char::is_whitespace))
        {
            let title = session_title(arg);
            if title.is_empty() {
                self.say("Enter a session name.");
                return true;
            }
            text = format!("/rename {title}");
        }
        match busy_slash_kind(&text) {
            BusySlash::QueueAfterTurn => {
                if self.busy.as_ref().is_none_or(|b| b.cancelled) {
                    return true;
                }
                let draft = std::mem::take(&mut self.draft);
                self.edited();
                self.enqueue(draft, "queue", false);
                true
            }
            BusySlash::ImmediateUi | BusySlash::ImmediateWorker | BusySlash::Unknown => {
                let draft = std::mem::take(&mut self.draft);
                let sanitized = masked(&text);
                let shown = if text.starts_with('/') && busy_slash_kind(&text) == BusySlash::Unknown
                {
                    "/…"
                } else if sanitized == text && !text.starts_with("/rename ") {
                    draft.text.trim()
                } else {
                    sanitized.as_str()
                };
                self.edited();
                self.history.follow();
                if !opens_panel(&text) {
                    self.history.push(Role::Command, shown);
                }
                match text.as_str() {
                    "/help" => {
                        self.history.show_help(help_entries(&self.data));
                    }
                    "/config" | "/options" => self.panel = Some(Panel::Settings(Config::new(1))),
                    "/status" | "/usage" => {
                        let tab = if text == "/status" { 0 } else { 2 };
                        self.panel = Some(Panel::Settings(Config::new(tab)));
                        self.fetch(if tab == 0 { "/status" } else { "/usage" });
                    }
                    "/exit" | "/quit" => self.quit(),
                    _ if busy_slash_kind(&text) == BusySlash::Unknown => self
                        .history
                        .push(Role::Notice, "Unknown command. Use /help for commands."),
                    _ => {
                        self.send(json!({"type":"busy_slash","text":text}));
                    }
                }
                self.remember(draft);
                true
            }
        }
    }
    fn can_follow(&self) -> bool {
        if self.draft.has_media() {
            return false;
        }
        let text = self.draft.expand();
        !text.is_empty() && !text.starts_with(['/', '!']) && !credential(&text)
    }
    fn followup(&mut self, kind: &str) {
        if self.busy.as_ref().is_none_or(|b| b.cancelled) {
            return;
        }
        let now = kind == "interrupt";
        if self.shell_ready() {
            // Only a finished reply makes way for a command, whichever key sent it.
            let draft = std::mem::take(&mut self.draft);
            self.enqueue(draft, "queue", false);
            self.edited();
        } else if now
            && self.draft.expand().split_whitespace().next() == Some("/compact")
            && !self.draft.has_media()
        {
            let draft = std::mem::take(&mut self.draft);
            self.enqueue(draft, "interrupt_compact", true);
            self.edited();
        } else if self.can_follow() {
            let front = kind == "steer" && self.history.streaming();
            let route = if front || now { "queue" } else { kind };
            let draft = std::mem::take(&mut self.draft);
            let id = self.enqueue(draft, route, front);
            if now {
                self.prioritize(&id);
            }
            self.edited();
        } else if now
            && self.draft.text.is_empty()
            && let Some(item) = self.pending.items.first()
        {
            self.prioritize(&item.id.clone());
        }
    }
    fn shell_ready(&self) -> bool {
        let text = self.draft.expand();
        text.strip_prefix('!').is_some_and(|c| !c.trim().is_empty())
            && !self.draft.has_media()
            && !credential(&text)
    }
    pub fn shell_mode(&self) -> bool {
        self.draft.shell() && !self.renaming
    }
    pub fn follow_label(&self) -> String {
        if self.draft.has_media() {
            return "Attachment draft · send when idle".into();
        }
        if self.draft.text.is_empty() {
            return String::new();
        }
        if credential(&self.draft.expand()) {
            return "Keep passwords out of chat".into();
        }
        if !self.can_follow() {
            let expanded = self.draft.expand();
            if expanded.starts_with('/') {
                if self
                    .suggestions
                    .get(self.selected)
                    .is_some_and(|s| s.0 != expanded)
                {
                    return "Tab complete · Esc dismiss".into();
                }
                if expanded.split_whitespace().next() == Some("/compact") {
                    return "Enter queue · Ctrl+Enter interrupt and compact".into();
                }
                return match busy_slash_kind(&expanded) {
                    BusySlash::QueueAfterTurn => "ENTER queue after turn".into(),
                    BusySlash::Unknown => "Unknown command".into(),
                    BusySlash::ImmediateUi | BusySlash::ImmediateWorker => {
                        "ENTER run command now".into()
                    }
                };
            }
            return if self.shell_ready() {
                "ENTER queue after turn".into()
            } else {
                String::new()
            };
        }
        let mode = field(&self.data, "while_working");
        let other = if mode == "steer" {
            "CTRL+Q queue"
        } else {
            "CTRL+S steer"
        };
        format!("ENTER {mode} · CTRL+ENTER send now · {other}")
    }
    fn recall(&mut self, down: bool) {
        if self.renaming || self.busy.as_ref().is_some_and(|b| b.cancelled) {
            return;
        }
        self.pointer = Default::default();
        if !down && !self.recall.browsing() && self.take_back() {
            return;
        }
        self.recall.browse(&mut self.draft, down);
        // Keep Up/Down for recall, even when the recalled text is a slash command.
        self.suggestions.clear();
    }
    pub fn cancel(&mut self) {
        if let Some(b) = &mut self.busy
            && !b.cancelled
        {
            b.cancelled = true;
            self.send(json!({"type":"cancel"}));
        }
    }
    pub fn key(&mut self, key: KeyEvent, width: usize, height: usize) {
        if key.kind == KeyEventKind::Release
            || (key.code == K::Esc && !key.modifiers.difference(M::SHIFT).is_empty())
        {
            return;
        }
        if callers::heard(&self.data).is_some() {
            callers::key(self, key, height);
            return;
        }
        if let Some(menu) = &mut self.panel {
            let action = match menu {
                Panel::Choice(p) => p.key(key),
                Panel::Settings(c) => c.key(key, &self.data),
            };
            self.act(action);
            return;
        }
        if self.awaiting_trust {
            if key.code == K::Esc
                || (key.modifiers == M::CONTROL && matches!(key.code, K::Char('c' | 'd')))
            {
                self.quit();
            }
            return;
        }
        if !self.renaming && self.queue_key(key) {
            return;
        }
        let mods = key.modifiers;
        let ctrl = mods == M::CONTROL;
        let shift = mods.contains(M::SHIFT);
        let chord = self.chord.take().is_some_and(|time| time > Instant::now());
        let busy = self.busy.is_some();
        let code = key.code;
        if self.renaming {
            match code {
                K::Esc | K::Enter | K::Char('c' | 'd')
                    if code == K::Esc || (code == K::Enter && mods.is_empty()) || ctrl =>
                {
                    self.rename(code != K::Enter);
                    return;
                }
                K::Enter | K::BackTab | K::Tab => return,
                _ => {}
            }
        }
        let shortcut = ptt_key(&self.data);
        let page = height.saturating_sub(1).max(1) as isize;
        match code {
            _ if code == shortcut.code && mods == shortcut.mods && !self.renaming => {
                if key.kind != KeyEventKind::Press {
                    return;
                }
                if self.data["no_voice"] == true {
                    self.say("Voice is disabled for this session.");
                } else {
                    self.send(json!({"type":"ptt"}));
                }
                return;
            }
            K::End if ctrl => {
                self.history.follow();
                return;
            }
            K::PageUp | K::PageDown => {
                self.history
                    .scroll(if code == K::PageUp { -page } else { page });
                return;
            }
            K::Char('b') if ctrl && self.busy.as_ref().is_some_and(|b| b.command.is_some()) => {
                self.send(json!({"type":"hand_off"}));
                return;
            }
            K::Char('o') if ctrl => {
                self.history.toggle(None);
                return;
            }
            K::Char('v') if ctrl => {
                self.tasks.add(platform::paste);
                return;
            }
            K::Char('c') if ctrl => {
                if busy {
                    self.cancel();
                } else if !self.draft.text.is_empty() {
                    self.draft = Draft::default();
                    self.edited();
                } else if self.exiting.is_some_and(|t| t > Instant::now()) {
                    self.quit();
                } else {
                    self.exiting = Some(Instant::now() + Duration::from_secs(2));
                }
                return;
            }
            K::Char('d') if ctrl && self.draft.text.is_empty() => {
                self.quit();
                return;
            }
            K::Esc => {
                if !self.suggestions.is_empty() {
                    self.dismissed = true;
                    self.suggestions.clear();
                } else if self.draft.text == "!" {
                    self.draft = Draft::default();
                    self.edited();
                } else if busy {
                    self.cancel();
                } else if self.data["ptt_recording"] == true {
                    self.send(json!({"type":"cancel"}));
                } else {
                    self.dismissed = true;
                    self.suggestions.clear();
                }
                return;
            }
            K::BackTab | K::Tab if (code == K::BackTab || shift) && !busy => {
                let current = mode(&self.data);
                if current < 5 {
                    let next = MODES[(current + 1) % 5].0;
                    self.data["mode"] = json!(next);
                    self.data["shell_allowed"] = json!(false);
                    if next == "ask" {
                        // Automatic access may have been the only grant. Wait for
                        // the core to confirm stored trust before completing paths.
                        self.data["trusted"] = json!(false);
                        self.suggest();
                    }
                    self.send(json!({"type":"mode","mode":next}));
                }
                return;
            }
            K::Tab if mods.is_empty() => {
                if self.dismissed {
                    self.dismissed = false;
                    self.suggest();
                }
                self.complete(true);
                return;
            }
            K::Char('x') if ctrl && busy => {
                self.chord = Some(Instant::now() + Duration::from_secs(2));
                return;
            }
            K::Char('q' | 's') if ctrl && busy => {
                if code == K::Char('q')
                    && self.draft.expand().starts_with('/')
                    && busy_slash_kind(&self.draft.expand()) == BusySlash::QueueAfterTurn
                {
                    self.busy_slash();
                    return;
                }
                self.followup(if code == K::Char('q') {
                    "queue"
                } else if chord {
                    "interrupt"
                } else {
                    "steer"
                });
                return;
            }
            K::Enter if mods == M::ALT || mods == M::SHIFT => self.draft.insert("\n"),
            K::Enter if ctrl && busy => {
                self.followup("interrupt");
                return;
            }
            K::Enter if mods.is_empty() || ctrl => {
                if !busy && self.draft.text[..self.draft.cursor].ends_with('\\') {
                    self.draft.delete(true, false);
                    self.draft.insert("\n");
                } else {
                    if busy {
                        if self.draft.expand().starts_with('/') {
                            self.busy_slash();
                        } else {
                            self.followup(if field(&self.data, "while_working") == "queue" {
                                "queue"
                            } else {
                                "steer"
                            });
                        }
                    } else {
                        self.submit();
                    }
                    return;
                }
            }
            K::Up | K::Down if !self.suggestions.is_empty() => {
                let len = self.suggestions.len();
                self.selected = (self.selected + if code == K::Down { 1 } else { len - 1 }) % len;
                return;
            }
            K::Up | K::Down => {
                let down = code == K::Down;
                if let Some(pos) = self.draft.layout(width).vertical(down) {
                    self.draft.move_to(pos, shift);
                    self.suggest();
                } else if !shift {
                    self.recall(down);
                }
                return;
            }
            K::Left | K::Right | K::Home | K::End => {
                let word = mods.intersects(M::CONTROL | M::ALT);
                let at = match code {
                    K::Left => self.draft.prev(word),
                    K::Right => self.draft.next(word),
                    K::Home => self.draft.line_start(),
                    _ => self.draft.line_end(),
                };
                self.draft.move_to(at, shift);
                self.suggest();
                return;
            }
            K::Char('a' | 'e' | 'b' | 'f') if ctrl => {
                let at = match code {
                    K::Char('a') => self.draft.line_start(),
                    K::Char('e') => self.draft.line_end(),
                    K::Char('b') => self.draft.prev(false),
                    _ => self.draft.next(false),
                };
                self.draft.move_to(at, false);
                self.suggest();
                return;
            }
            K::Char('k') if ctrl => self
                .draft
                .replace(self.draft.cursor..self.draft.line_end(), ""),
            K::Char('u') if ctrl => self
                .draft
                .replace(self.draft.line_start()..self.draft.cursor, ""),
            K::Char('w') if ctrl => self.draft.delete(true, true),
            K::Char('d') if ctrl => self.draft.delete(false, false),
            K::Backspace | K::Delete => self
                .draft
                .delete(code == K::Backspace, mods.intersects(M::CONTROL | M::ALT)),
            K::Char(c) if mods.difference(M::SHIFT).is_empty() && !c.is_control() => {
                self.draft.insert(&c.to_string())
            }
            _ => return,
        }
        self.edited();
    }
}
