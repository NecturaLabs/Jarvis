//! Own all non-rendering state on one worker. Route interrupts independently
//! so a blocked gateway read or local command cannot hold the terminal.
mod followups;
#[cfg(test)]
mod slash_tests;
use crate::{
    Args, Profile, Reply, account,
    host::{self, Runtime},
    sessions::{self, Session},
    storage,
};
use anyhow::{Context, Result, ensure};
use jarvis_contracts::{CHOICES, TEXTS};
use jarvis_engine::{
    Interaction,
    agent::{self, ContextEstimate},
};
use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    path::PathBuf,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
        mpsc::{self, Receiver, Sender},
    },
    thread,
    time::Instant,
};

#[derive(Clone, Default)]
struct LiveSnapshot {
    followups: followups::Followups,
    /// The commands of this chat that run in the background.
    tasks: jarvis_local::Tasks,
    /// Turns that began by themselves since the user last wrote.
    woken: usize,
    profile: Option<Profile>,
    session_id: String,
    title: String,
    selected: Option<String>,
    gateway_server: String,
    media_dir: Option<PathBuf>,
    config_file: PathBuf,
    audit_file: PathBuf,
    context_report: String,
    context_pct: usize,
    effort: String,
    wake_listening: bool,
}

impl LiveSnapshot {
    /// Returns how many commands ended because the chat is another one now.
    fn sync(&mut self, rt: &Runtime, wake_listening: bool, context: ContextEstimate) -> usize {
        self.profile = Some(rt.host.p.clone());
        let mut ended = 0;
        if self.session_id != rt.host.session.conv.sid {
            self.tasks.close();
            ended = self.tasks.closed();
            self.followups = followups::Followups::default();
            self.session_id = rt.host.session.conv.sid.clone();
        }
        self.title = field(&rt.host.session.conv.meta, "title").to_owned();
        self.selected = rt.selected.clone();
        self.gateway_server = rt.host.gateway.server().to_owned();
        self.media_dir = rt.host.session.media_dir();
        self.config_file = rt.host.p.config.join("config.toml");
        self.audit_file = rt.host.p.state.join("audit.jsonl");
        self.context_report = context.report;
        self.context_pct = context.percent;
        self.effort = rt.effort.clone();
        self.wake_listening = wake_listening;
        ended
    }
}

enum StatusUpdate {
    Refresh,
    Background,
    Saved(String),
    ModelSelected,
}

/// How many turns in a row may begin by themselves before the user writes again.
const MOST_WOKEN: usize = 20;

struct Terminal {
    tx: Sender<Value>,
    /// Leads back into `rx`.
    relay: Sender<Value>,
    rx: Receiver<Value>,
    cancel: Arc<AtomicBool>,
    pending: VecDeque<Value>,
    stopping: bool,
    live: Arc<Mutex<LiveSnapshot>>,
    #[cfg(feature = "voice")]
    voice: crate::audio::Voice,
}
fn field<'a>(event: &'a Value, k: &str) -> &'a str {
    event[k].as_str().unwrap_or_default()
}
impl Drop for Terminal {
    fn drop(&mut self) {
        let tasks = self.live.lock().map(|live| live.tasks.clone());
        if let Ok(tasks) = tasks {
            tasks.close();
        }
        // The input router also holds a sender until the display exits.
        let _ = self.tx.send(json!({"type":"exit"}));
    }
}

impl Terminal {
    fn process(&mut self, rt: &mut Runtime, event: Value) {
        let event = if event["type"] == "pending_ready" {
            let Some(next) = self
                .live
                .lock()
                .ok()
                .and_then(|mut live| live.claim(&self.tx, false))
            else {
                return;
            };
            if !rt.active() || next["session_id"] != rt.host.session.conv.sid {
                self.notice("Session changed. The pending request was not sent.");
                return;
            }
            self.cancel.store(false, Ordering::Release);
            next
        } else {
            event
        };
        // The router can see Esc before this worker picks up the submission.
        // An interrupt carries its own replacement request.
        let kind = field(&event, "type");
        if matches!(kind, "interrupt" | "cancel") {
            self.cancel.store(false, Ordering::Release);
        }
        self.follow(rt);
        if let Err(err) = handle(rt, self, event) {
            self.emit(json!({"type":"error","text":storage::redacted(&err.to_string())}));
        }
    }
    /// Hear of what the commands of this chat do, also after a turn.
    fn follow(&mut self, rt: &Runtime) {
        let tasks = rt.host.local.tasks().clone();
        let (tx, relay) = (self.tx.clone(), self.relay.clone());
        let session = rt.host.session.conv.sid.clone();
        tasks.listen(move |event| {
            let _ = match event {
                jarvis_local::Event::Line(line) => tx.send(json!({"type":"progress","phase":"tool","name":"run_command","line":storage::redacted(&line)})),
                jarvis_local::Event::Task(id, command, state) => tx.send(json!({"type":"job","session_id":session,"id":id,"name":storage::redacted(&command),"state":state})),
                jarvis_local::Event::Notice => relay.send(json!({"type":"woken"})),
            };
        });
        tasks.guard(rt.host.session.job_guard(rt.host.p.clone()));
        if let Ok(mut live) = self.live.lock() {
            live.tasks = tasks;
        }
    }
    /// What the background commands have to tell, if a turn may begin with it. Whatever the user
    /// sends goes first and takes the news along.
    fn news(&mut self, rt: &Runtime) -> Vec<String> {
        let tasks = rt.host.local.tasks();
        if !tasks.has_notices() || !rt.active() || self.stopping {
            return vec![];
        }
        let count = match self.live.lock() {
            Ok(mut live) if !live.waiting() => {
                live.woken += 1;
                live.woken
            }
            _ => return vec![],
        };
        if count > MOST_WOKEN {
            if count == MOST_WOKEN + 1 {
                self.notice(format!("Jarvis went on by itself {MOST_WOKEN} times and waits for you now. Write something to go on."));
            }
            return vec![];
        }
        let news = tasks.notices();
        let first = |text: &String| text.lines().next().unwrap_or_default().to_owned();
        let titles: Vec<_> = news.iter().map(first).collect();
        self.notice(titles.join("\n"));
        news
    }
    fn defer(&mut self, msg: Value) {
        match field(&msg, "type") {
            "exit" => self.stopping = true,
            "queue" | "steer" | "recall" | "queue_edit" | "send_now" | "interrupt_compact" => {
                if let Ok(mut live) = self.live.lock()
                    && live.route(&msg, &self.tx, &self.cancel)
                {
                    self.pending.push_back(json!({"type":"pending_ready"}));
                }
            }
            "interrupt" => self.pending.push_front(msg),
            "cancel" | "approval" | "choice" => {}
            _ => self.pending.push_back(msg),
        }
    }
    fn choose(&mut self, approval: bool, prompt: &str, choices: &[String]) -> Option<String> {
        if choices.is_empty() {
            return None;
        }
        let key = jarvis_engine::conversation::id();
        self.emit(json!({"type":if approval{"approval"}else{"picker"},"id":key,"text":prompt,"choices":choices}));
        while let Ok(event) = self.rx.recv() {
            if matches!(field(&event, "type"), "cancel" | "exit" | "interrupt") {
                self.defer(event);
                return None;
            }
            if event["type"] == if approval { "approval" } else { "choice" } && event["id"] == key {
                return event["choice"]
                    .as_str()
                    .filter(|s| choices.iter().any(|v| v == s))
                    .map(str::to_owned);
            }
            self.defer(event);
        }
        self.stopping = true;
        None
    }
    fn notice(&mut self, msg: impl AsRef<str>) {
        self.emit(json!({"type":"notice","text":msg.as_ref()}));
    }
    fn status(&mut self, rt: &Runtime, load: bool) {
        self.send_status(rt, load, StatusUpdate::Refresh);
    }
    fn send_status(&mut self, rt: &Runtime, load: bool, update: StatusUpdate) {
        #[cfg(feature = "voice")]
        let wake_listening = self.voice.listening();
        #[cfg(not(feature = "voice"))]
        let wake_listening = false;
        let context = rt.context_estimate();
        let percent = context.percent;
        let ended = (self.live.lock()).map_or(0, |mut live| live.sync(rt, wake_listening, context));
        if let Some(said) = stopped_said(ended) {
            self.notice(said);
        }
        let mut data = json!({"type":"status","model":rt.host.model,"effort":rt.effort,"mode":rt.mode,"session_id":rt.host.session.conv.sid,
            "title":rt.host.session.conv.meta["title"],"context_pct":percent,
            "time_format":rt.host.p.text("chat","time_format","12h"),"number_format":rt.host.p.text("chat","number_format","comma"),"while_working":rt.host.p.text("chat","while_working","steer"),
            "media_dir":rt.host.session.media_dir(),"trusted":rt.host.local.allowed(),"shell_allowed":rt.host.local.commands_approved(),"vision":rt.vision});
        match update {
            StatusUpdate::Refresh => {}
            StatusUpdate::Background => data["background"] = json!(true),
            StatusUpdate::Saved(label) => data["setting_saved"] = json!(label),
            StatusUpdate::ModelSelected => data["model_selected"] = json!(rt.host.model),
        }
        if load {
            data["history"] = json!(rt.host.session.history());
            data["plan"] = rt.host.session.conv.data["plan"].clone();
        }
        self.emit(data)
    }
}
impl Interaction for Terminal {
    fn emit(&mut self, event: Value) {
        if self.tx.send(event).is_err() {
            self.stopping = true;
            self.cancel.store(true, Ordering::Release);
        }
    }
    fn approve(&mut self, q: Value) -> String {
        let choices: Vec<_> = q["choices"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|s| s.as_str().map(str::to_owned))
            .collect();
        let Some(msg) = storage::approval_text(&q) else {
            self.notice("Cannot show the full action safely. Permission denied.");
            return "deny".into();
        };
        if self.cancel.load(Ordering::Acquire) {
            return "deny".into();
        }
        self.choose(true, &msg, &choices)
            .unwrap_or_else(|| "deny".into())
    }
    fn settling(&mut self, active: bool) {
        if let Ok(mut live) = self.live.lock() {
            live.settling(active, &self.cancel);
        }
    }
    fn takes_back(&mut self) -> bool {
        self.live.lock().is_ok_and(|live| !live.waiting())
    }
    fn steer(&mut self) -> Vec<jarvis_engine::Steer> {
        while let Ok(event) = self.rx.try_recv() {
            self.defer(event);
        }
        let mut words = vec![];
        if let Ok(mut live) = self.live.lock() {
            while let Some(item) = live.claim(&self.tx, true) {
                let _ = self
                    .tx
                    .send(json!({"type":"accepted","id":item["id"],"text":item["text"]}));
                words.push(field(&item, "text").to_owned().into());
            }
        }
        words
    }
}
/// Sampling has its own lifetime. Cancelling one model answer does not end it.
struct ProjectMonitor {
    stop: Arc<AtomicBool>,
    worker: Option<thread::JoinHandle<()>>,
}
impl ProjectMonitor {
    fn start(rt: &Runtime, tx: Sender<Value>) -> Option<Self> {
        if !rt.host.local.trusted()
            || rt
                .host
                .p
                .setting("chat", "project_line")
                .and_then(|v| v.as_bool())
                == Some(false)
        {
            return None;
        }
        let folder = rt.host.folder.clone();
        let state = rt.host.p.state.clone();
        let identity = sessions::folder_id(&folder).ok()?;
        let account = rt.host.gateway.account();
        let stop = Arc::new(AtomicBool::new(false));
        let signal = stop.clone();
        let worker = thread::Builder::new()
            .name("jarvis-project".into())
            .spawn(move || {
                let active = || {
                    !signal.load(Ordering::Acquire)
                        && jarvis_local::is_trusted(&folder, &state)
                        && sessions::folder_id(&folder).is_ok_and(|v| v == identity)
                        && jarvis_gateway::saved_account(&state).is_ok_and(|v| v == account)
                };
                while active() {
                    let mut report = crate::project::report(&folder, &signal);
                    report["type"] = json!("project");
                    if !active() || tx.send(report).is_err() {
                        break;
                    }
                    thread::park_timeout(std::time::Duration::from_secs(60));
                }
            })
            .ok()?;
        Some(Self {
            stop,
            worker: Some(worker),
        })
    }
}
impl Drop for ProjectMonitor {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(t) = self.worker.take() {
            t.thread().unpark();
            let _ = t.join();
        }
    }
}

fn service_status(
    gateway: &jarvis_gateway::Gateway,
    selected: Option<&str>,
    cancel: &AtomicBool,
) -> (Value, Value) {
    thread::scope(|s| {
        let linked =
            s.spawn(|| gateway.request("GET", "/gateway/v1/spotify/status", &Value::Null, cancel));
        let probe = gateway.probe(selected, cancel).unwrap_or_default();
        (
            probe,
            linked.join().ok().and_then(Result::ok).unwrap_or_default(),
        )
    })
}

pub fn apply_model(rt: &mut Runtime, model: &Value) {
    // Servers before 2026-12-22 never said, and a model taken for blind checks its pages unseen.
    rt.vision = model["pictures"] != false;
    rt.host.model = model["name"].as_str().unwrap_or("Jarvis").to_owned();
    rt.context = model["context"]
        .as_u64()
        .unwrap_or(49152)
        .clamp(1024, 1048576) as usize;
}

pub fn run(p: Profile, folder: PathBuf, args: &Args) -> Result<Reply> {
    let mode = args.mode();
    let effort = args.effort.clone().unwrap_or_else(|| p.effort().into());
    let trusted = jarvis_local::is_trusted(&folder, &p.state);
    let forced = matches!(mode, "yolo" | "yolofr");
    let resume = args.resume.clone().or_else(|| {
        if args.latest {
            sessions::list(&p, &folder).ok()?.first()?["session_id"]
                .as_str()
                .map(str::to_owned)
        } else {
            None
        }
    });
    let session = Session::terminal(
        &p,
        &folder,
        &effort,
        resume.as_deref().filter(|s| !s.is_empty()),
    )?;
    let gateway = jarvis_gateway::Gateway::new(p.state.clone()).map_err(anyhow::Error::msg)?;
    let cancel = Arc::new(AtomicBool::new(false));
    let (model, spotify) = if trusted || forced {
        service_status(&gateway, None, &cancel)
    } else {
        (Value::Null, Value::Null)
    };
    let model_name = model["name"].as_str().unwrap_or("Jarvis");
    ensure!(
        session.retained() && session.current_owner(&p) && gateway.active(),
        "Sign-in or session changed"
    );
    let wake_at_start = !args.no_voice && (args.listen || p.enabled("client", "wake_enabled"));
    let monitor = p
        .setting("chat", "toolbar")
        .and_then(|v| v.as_bool())
        .unwrap_or(true);
    let mut initial = json!({"version":crate::display_version(),"build":option_env!("JARVIS_BUILD_NUMBER").unwrap_or("dev"),"date":option_env!("JARVIS_BUILD_DATE").unwrap_or("development"),"folder":folder,"session_id":session.conv.sid,"model":model_name,"effort":effort,"mode":mode,"history":session.history(),"notice":session.notice,"plan":session.conv.data["plan"],"input_history":sessions::input_history(&p),"title":session.conv.meta["title"],"trusted":trusted||forced,"time_format":p.text("chat","time_format","12h"),"number_format":p.text("chat","number_format","comma"),"while_working":p.text("chat","while_working","steer"),"spotify_linked":spotify["linked"].as_bool(),"voice":"off","ptt_key":p.text("client","ptt_key","c-g"),"no_voice":args.no_voice,"vision":model["pictures"],"attachments":true,"monitor_resources":monitor,"starting_wake":wake_at_start});
    // A startup event can be mistaken for the first slash reply by a line reader.
    // So the notice and trusted sessions' estimates come with the initial frame.
    enum Startup {
        Ready(Box<Runtime>),
        Review(Box<Session>),
    }
    let mut snapshot = LiveSnapshot::default();
    let startup = if trusted || forced {
        let mut rt = host::open(
            p.clone(),
            folder.clone(),
            "interactive",
            mode,
            &effort,
            session,
        )?;
        apply_model(&mut rt, &model);
        let context = rt.context_estimate();
        initial["context_pct"] = json!(context.percent);
        snapshot.sync(&rt, false, context);
        Startup::Ready(Box::new(rt))
    } else {
        Startup::Review(Box::new(session))
    };
    let (events, input) = mpsc::channel::<Value>();
    let (relay, rx) = mpsc::channel();
    let (tx, display) = mpsc::channel();
    let live = Arc::new(Mutex::new(snapshot));
    let exiting = Arc::new(AtomicBool::new(false));
    let update_relay = relay.clone();
    let wake_relay = relay.clone();
    let pending = jarvis_distribution::startup_update(move |build| {
        let _ = update_relay.send(json!({"type":"verified_update","target":format!("b{build}")}));
    });
    #[cfg(feature = "voice")]
    let voice = crate::audio::Voice::new(!args.no_voice, relay.clone());
    let signal = cancel.clone();
    let router_tx = tx.clone();
    let router_live = Arc::clone(&live);
    let router_exit = Arc::clone(&exiting);
    let router = thread::spawn(move || {
        for message in input {
            let kind = field(&message, "type");
            if kind == "job_stop" {
                if let Ok(live) = router_live.lock()
                    && message["session_id"] == live.session_id
                {
                    live.tasks.stop(field(&message, "id"));
                }
                continue;
            }
            if kind == "hand_off" {
                if let Ok(live) = router_live.lock() {
                    live.tasks.hand_off();
                }
                continue;
            }
            if matches!(kind, "exit" | "interrupt" | "cancel") {
                if kind == "exit" {
                    router_exit.store(true, Ordering::Release);
                }
                signal.store(true, Ordering::Release);
            }
            if matches!(
                kind,
                "queue" | "steer" | "recall" | "queue_edit" | "send_now" | "interrupt_compact"
            ) {
                if let Ok(mut live) = router_live.lock()
                    && live.route(&message, &router_tx, &signal)
                {
                    let _ = relay.send(json!({"type":"pending_ready"}));
                }
                continue;
            }
            if kind == "busy_slash" {
                handle_busy_slash(
                    field(&message, "text"),
                    &router_live,
                    &router_tx,
                    &relay,
                    &router_exit,
                );
                continue;
            }
            if relay.send(message).is_err() {
                break;
            }
        }
        router_exit.store(true, Ordering::Release);
        signal.store(true, Ordering::Release);
        let _ = relay.send(json!({"type":"exit"}));
    });
    let worker_live = Arc::clone(&live);
    let worker = thread::spawn(move || -> Result<()> {
        let mut ui = Terminal {
            tx,
            relay: wake_relay,
            rx,
            cancel,
            pending: VecDeque::new(),
            stopping: false,
            live: worker_live,
            #[cfg(feature = "voice")]
            voice,
        };
        let (mut rt, model) = match startup {
            Startup::Ready(rt) => (*rt, model),
            Startup::Review(session) => {
                let choice=ui.choose(true,&format!("Trust folder {}?\nJarvis can then read and edit the files here, run commands and follow the project's own instructions. Trust only files you recognize. Your yes is remembered for this folder.",folder.display()),&["deny".into(),"Trust this folder".into()]);
                if choice.as_deref() != Some("Trust this folder") {
                    return Ok(());
                }
                jarvis_local::trust(&folder, &p.state).map_err(anyhow::Error::msg)?;
                let mut rt = host::open(p, folder, "interactive", mode, &effort, *session)?;
                let (model, spotify) = service_status(&rt.host.gateway, None, &ui.cancel);
                apply_model(&mut rt, &model);
                ui.emit(json!({"type":"status","spotify_linked":spotify["linked"].as_bool()}));
                ui.status(&rt, false);
                (rt, model)
            }
        };
        let _monitor = ProjectMonitor::start(&rt, ui.tx.clone());
        if model["reachable"] == true {
            rt.host.gateway.warm_chat(&ui.cancel);
        }
        if resume.as_deref() == Some("") {
            slash(&mut rt, &mut ui, "/resume")?;
        }
        if wake_at_start && let Err(err) = slash(&mut rt, &mut ui, "/wake on") {
            ui.emit(json!({"type":"error","text":err.to_string()}));
        }
        while !ui.stopping {
            let Some(event) = ui.pending.pop_front().or_else(|| ui.rx.recv().ok()) else {
                break;
            };
            ui.process(&mut rt, event);
        }
        Ok(())
    });
    let result = jarvis_terminal::run(initial, events, display);
    let _ = router.join();
    worker
        .join()
        .map_err(|_| anyhow::anyhow!("Client worker stopped"))??;
    result?;
    let ended = live.lock().map_or(0, |live| live.tasks.closed());
    if let Some(said) = stopped_said(ended) {
        eprintln!("{said}");
    }
    if let Some(check) = pending {
        match check.finish() {
            Ok(Some(message)) => eprintln!("{message}"),
            Ok(None) => {}
            Err(e) => eprintln!("Jarvis update skipped. {e}"),
        }
    }
    Ok(Reply::message(0, ""))
}

const UNKNOWN_COMMAND: &str =
    "Unknown command. Try /status for session details or /help for commands.";

fn setting_label(key: &str, value: &str) -> String {
    let name = match key {
        "effort" => "Effort",
        "time_format" => "Time format",
        "number_format" => "Number format",
        "while_working" => "Enter while working",
        _ => unreachable!(),
    };
    format!("{name} · {value}")
}

/// The setting a command changes: its section, its name and the values it may have.
fn choice_setting(cmd: &str) -> (&'static str, &'static str, &'static [&'static str]) {
    const EFFORT: [&str; 4] = CHOICES.at("effort").names();
    const TIME: [&str; 2] = CHOICES.at("time_format").names();
    const NUMBER: [&str; 3] = CHOICES.at("number_format").names();
    const WORKING: [&str; 2] = CHOICES.at("while_working").names();
    match cmd {
        "/effort" => ("client", "effort", &EFFORT),
        "set:time_format" => ("chat", "time_format", &TIME),
        "set:number_format" => ("chat", "number_format", &NUMBER),
        _ => ("chat", "while_working", &WORKING),
    }
}

/// What to say of commands that ended because their chat did.
fn stopped_said(count: usize) -> Option<String> {
    Some(match count {
        0 => return None,
        1 => "The command that ran in the background was stopped with the chat.".into(),
        _ => format!("{count} commands that ran in the background were stopped with the chat."),
    })
}

/// `/tasks`: what runs in the background, or the end of one of them.
fn tasks_said(tasks: &jarvis_local::Tasks, arg: &str) -> String {
    let running = tasks.running();
    if let Some(id) = arg.strip_prefix("stop") {
        let id = id.trim();
        return if tasks.stop(id) {
            format!("{id} is being stopped.")
        } else {
            format!("Nothing runs in the background as '{id}'. Use /tasks for the list.")
        };
    }
    if running.is_empty() {
        return "Nothing runs in the background.".into();
    }
    let mut lines = vec!["Commands in the background:".to_owned()];
    lines.extend(running.iter().map(|(id, command, how)| {
        let command: String = command
            .lines()
            .next()
            .unwrap_or_default()
            .chars()
            .take(200)
            .collect();
        format!("{id} · {} · {how}", storage::redacted(&command))
    }));
    lines.push("Stop one with /tasks stop and its name, or with Ctrl+P and Del.".into());
    lines.join("\n")
}

fn handle_busy_slash(
    text: &str,
    live: &Arc<Mutex<LiveSnapshot>>,
    tx: &Sender<Value>,
    relay: &Sender<Value>,
    exiting: &Arc<AtomicBool>,
) {
    let (cmd, arg) = text
        .split_once(char::is_whitespace)
        .map(|(k, v)| (k, v.trim()))
        .unwrap_or((text, ""));
    let Ok(snap) = live.lock().map(|g| g.clone()) else {
        return;
    };
    let send_notice = |msg: String| {
        let _ = tx.send(json!({"type":"notice","text":msg}));
    };
    match cmd {
        "/tasks" => send_notice(tasks_said(&snap.tasks, arg)),
        "/context" => {
            send_notice(if snap.context_report.is_empty() {
                "Context report unavailable yet.".into()
            } else {
                snap.context_report
            });
        }
        "/effort" | "set:time_format" | "set:number_format" | "set:while_working" => {
            let Some(mut p) = snap.profile.clone() else {
                return;
            };
            let (section, key, choices) = choice_setting(cmd);
            if arg.is_empty() {
                let current = if key == "effort" {
                    snap.effort.clone()
                } else {
                    p.text(section, key, choices[0]).to_owned()
                };
                send_notice(format!(
                    "{cmd} · {current}. Options: {}.",
                    choices.join(", ")
                ));
                return;
            }
            let choice = arg.to_ascii_lowercase();
            if !choices.contains(&choice.as_str()) {
                send_notice(format!(
                    "Unknown setting. Use one of: {}.",
                    choices.join(", ")
                ));
                return;
            }
            if let Err(err) = p.set_text(section, key, &choice) {
                send_notice(storage::redacted(&err));
                return;
            }
            if let Ok(mut guard) = live.lock() {
                guard.profile = Some(p);
                if key == "effort" {
                    guard.effort = choice.clone();
                }
            }
            let _ = tx.send(
                json!({"type":"status", key: choice, "setting_saved":setting_label(key, &choice)}),
            );
            let _ = relay.send(json!({"type":"sync_state","key":key,"value":choice}));
        }
        "/rename" => {
            if arg.is_empty() {
                send_notice("Use /rename followed by a name.".into());
                return;
            }
            let title: String = storage::redacted(arg).chars().take(40).collect();
            if let Ok(mut guard) = live.lock() {
                guard.title = title.clone();
            }
            let _ = tx.send(json!({"type":"status","title":title}));
            let _ = relay.send(json!({"type":"sync_state","key":"title","value":title}));
        }
        "/compact" | "/new" | "/resume" | "/model" | "/clear" | "/mode" => {
            let kind = if cmd == "/compact" {
                "compact"
            } else {
                "command"
            };
            if let Ok(mut live) = live.lock()
                && live.route(
                    &json!({"type":"queue","kind":kind,"text":text}),
                    tx,
                    exiting,
                )
            {
                let _ = relay.send(json!({"type":"pending_ready"}));
            }
        }
        "/wake" => {
            let lower = arg.to_ascii_lowercase();
            if matches!(lower.as_str(), "on" | "start" | "off" | "stop") {
                let _ = relay.send(json!({"type":"queue","kind":"command","text":text}));
                send_notice(format!("Queued {text} for after this turn."));
            } else {
                send_notice(format!(
                    "Wake listening: {} (use /wake on or /wake off)",
                    if snap.wake_listening {
                        "listening"
                    } else {
                        "off"
                    }
                ));
            }
        }
        "/status" | "/usage" | "/spotify" => {
            let Some(p) = snap.profile.clone() else {
                return;
            };
            let tx = tx.clone();
            let cancel = Arc::clone(exiting);
            let live = Arc::clone(live);
            let cmd = cmd.to_owned();
            let arg = arg.to_owned();
            let _ = thread::Builder::new()
                .name("jarvis-busy-slash".into())
                .spawn(move || match cmd.as_str() {
                    "/status" => {
                        let (model, spotify) = jarvis_gateway::Gateway::new(p.state.clone())
                            .map(|g| service_status(&g, snap.selected.as_deref(), &cancel))
                            .unwrap_or_default();
                        let Ok(current) = live.lock() else { return; };
                        if current.session_id != snap.session_id || current.selected != snap.selected {
                            return;
                        }
                        let _ = tx.send(json!({
                            "type":"status",
                            "context_pct":current.context_pct,
                            "time_format":current.profile.as_ref().map(|p|p.text("chat","time_format","12h")),
                            "spotify_linked":spotify["linked"].as_bool(),
                            "session_id":snap.session_id,
                            "title":current.title,
                            "model":model["name"].as_str().unwrap_or("unreachable"),
                            "gateway":snap.gateway_server,
                            "media_dir":snap.media_dir,
                            "config_file":snap.config_file,
                            "audit_file":snap.audit_file,
                        }));
                    }
                    "/usage" => {
                        let event = match jarvis_gateway::Gateway::new(p.state.clone())
                            .and_then(|g| g.usage(&cancel))
                        {
                            Ok(v) => json!({"type":"status","usage":v}),
                            Err(e) => json!({"type":"status","usage_text":storage::redacted(&e)}),
                        };
                        let _ = tx.send(event);
                    }
                    "/spotify" => {
                        let action = arg
                            .split_whitespace()
                            .next()
                            .unwrap_or("status")
                            .to_ascii_lowercase();
                        if !matches!(action.as_str(), "status" | "login" | "logout") {
                            let _ = tx.send(json!({"type":"notice","text":"Usage: /spotify [status | login | logout]"}));
                            return;
                        }
                        match account::query(&p, "spotify", &action, &cancel) {
                            Ok(response) => {
                                let _ = tx.send(json!({"type":"notice","text":response.human}));
                                if response.code == 0
                                    && let Some(linked) = response.data["linked"].as_bool()
                                {
                                    let _ = tx.send(json!({"type":"status","spotify_linked":linked}));
                                }
                            }
                            Err(err) => {
                                let _ = tx.send(json!({"type":"notice","text":storage::redacted(&err.to_string())}));
                            }
                        }
                    }
                    _ => {}
                });
        }
        _ => send_notice(UNKNOWN_COMMAND.into()),
    }
}
fn rename(rt: &mut Runtime, title: &str) -> Result<()> {
    let previous = rt.host.session.conv.meta["title"].take();
    rt.host.session.conv.meta["title"] = json!(
        storage::redacted(title)
            .chars()
            .take(40)
            .collect::<String>()
    );
    if let Err(error) = rt.host.session.save(&rt.host.p) {
        rt.host.session.conv.meta["title"] = previous;
        return Err(error);
    }
    Ok(())
}

fn handle(rt: &mut Runtime, ui: &mut Terminal, event: Value) -> Result<()> {
    #[cfg(feature = "voice")]
    if event["type"] == "voice" {
        if !ui.voice.accepts(&event) {
            return Ok(());
        }
        let e = &event["event"];
        match field(e, "type") {
            "wake" => ui.notice(format!("Heard wake word ({})", field(e, "phrase"))),
            "error" => ui.notice(format!("Voice: {}", field(e, "error"))),
            "dictation" => ui.emit(e.clone()),
            "final" => return handle(rt, ui, json!({"type":"spoken","text":e["text"]})),
            "stopped" => {
                ui.voice.close();
                ui.emit(ui.voice.status());
            }
            _ => {}
        }
        return Ok(());
    }
    let kind = field(&event, "type");
    let cancel = ui.cancel.clone();
    match kind {
        "verified_update" => {
            ui.emit(json!({"type":"status","update_target":event["target"]}));
            return Ok(());
        }
        "input_history" => {
            if rt.active()
                && let Err(err) = sessions::save_input(&rt.host.p, field(&event, "text"))
            {
                ui.notice(format!("Input history unavailable: {err}"));
            }
            return Ok(());
        }
        "exit" => {
            ui.stopping = true;
            return Ok(());
        }
        "mode" => {
            rt.change_mode(field(&event, "mode"))?;
            ui.status(rt, false);
            return Ok(());
        }
        "ptt" => {
            #[cfg(feature = "voice")]
            {
                ui.voice.toggle(rt, false)?;
                ui.emit(ui.voice.status());
            }
            #[cfg(not(feature = "voice"))]
            ui.notice("Dictation requires the voice component.");
            return Ok(());
        }
        #[cfg(feature = "voice")]
        "cancel" if !ui.voice.listening() => {
            ui.voice.close();
            ui.emit(ui.voice.status());
            return Ok(());
        }
        "sync_state" => {
            let key = field(&event, "key");
            let value = field(&event, "value");
            // The router has already saved this setting. Rewriting the file here
            // would overwrite changes made in another session during the turn.
            match key {
                "effort" => {
                    rt.host.p.settings["client"][key] = toml_edit::value(value);
                    rt.effort = value.to_owned();
                }
                "time_format" | "number_format" | "while_working" => {
                    rt.host.p.settings["chat"][key] = toml_edit::value(value);
                }
                "title" => {
                    if let Err(error) = rename(rt, value) {
                        ui.status(rt, false);
                        return Err(error);
                    }
                }
                _ => {}
            }
            ui.status(rt, false);
            return Ok(());
        }
        "setting" => {
            slash(rt, ui, field(&event, "text"))?;
            ui.emit(json!({"type":"status","busy":false}));
            return Ok(());
        }
        "submit" | "spoken" | "queue" | "steer" | "interrupt" | "woken" => {}
        _ => return Ok(()),
    }
    let text = field(&event, "text");
    let files = event["attachments"]
        .as_array()
        .map_or(&[][..], Vec::as_slice);
    ensure!(
        files.is_empty()
            || (rt.active() && rt.vision && kind == "submit" && !text.starts_with(['/', '!'])),
        "Only attach media to a new message with a vision model."
    );
    let command = kind == "submit"
        || (kind == "queue" && matches!(field(&event, "kind"), "compact" | "command"));
    if command && text.starts_with('/') {
        if kind == "queue" {
            ui.emit(json!({"type":"accepted","id":event["id"],"text":text}));
        }
        slash(rt, ui, text)?;
        ui.emit(json!({"type":"status","busy":false}));
        return Ok(());
    }
    let news = if kind == "woken" { ui.news(rt) } else { vec![] };
    if text.trim().is_empty() && files.is_empty() && news.is_empty() {
        return Ok(());
    }
    if news.is_empty()
        && let Ok(mut live) = ui.live.lock()
    {
        live.woken = 0;
    }
    if matches!(kind, "spoken" | "queue" | "steer" | "interrupt") {
        ui.emit(json!({"type":"accepted","id":event["id"],"text":text}));
        ui.emit(json!({"type":"status","busy":true}));
    }
    if !news.is_empty() {
        ui.emit(json!({"type":"status","busy":true}));
    }
    let start = Instant::now();
    let turns = rt.host.session.conv.turns().len();
    let result = if !news.is_empty() {
        let result = rt.woken(&news, &cancel, ui).map(|reply| (reply, false));
        if result.is_err() && rt.host.session.conv.turns().len() == turns {
            // Nothing of the turn stays, so what it was about is told with the next message.
            rt.host.local.tasks().untold(news.clone());
        }
        result
    } else if command && text.starts_with('!') {
        rt.direct_command(text, &cancel, ui)
    } else {
        let submission = host::submission(files)?;
        rt.turn_parts(text, text, &[], submission, &cancel, ui)
            .map(|reply| (reply, false))
    };
    // A command that did not run has no reply, only its literal outcome.
    let (reply, literal) = match result {
        Err(err)
            if cancel.load(Ordering::Acquire)
                && (err.is::<agent::Cancelled>()
                    || err
                        .downcast_ref::<jarvis_gateway::ChatError>()
                        .is_some_and(|e| e.code == "cancelled")) =>
        {
            // Clear the consumed signal before the editor can submit another
            // turn. Later cancellation during title generation belongs to it.
            cancel.store(false, Ordering::Release);
            let back = std::mem::take(&mut rt.given_back);
            ui.emit(json!({"type":"answer","text":"","cancelled":true,"restore":back}));
            return Ok(());
        }
        other => other?,
    };
    let blocked = rt
        .receipts
        .iter()
        .filter(|r| agent::display_outcome(r) == "blocked")
        .count();
    let elapsed = start.elapsed();
    let mut event =
        json!({"type":"answer","text":reply,"elapsed":elapsed.as_secs_f64(),"blocked":blocked});
    if literal {
        event["literal"] = json!(true);
    }
    let timing = jarvis_terminal::reply_timing_with_estimate(&event, elapsed, rt.estimated_tps);
    event["timing"] = json!(timing);
    if !literal
        && rt.active()
        && let Some(uid) = rt
            .host
            .session
            .conv
            .turns()
            .last()
            .and_then(|t| t["uid"].as_str())
            .map(String::from)
    {
        rt.host.session.conv.meta["timings"][uid] = json!(timing);
        if let Err(error) = rt.host.session.save(&rt.host.p) {
            ui.notice(format!(
                "Reply saved, but timing could not be updated. {error}"
            ));
        }
    }
    ui.emit(event);
    if !files.is_empty()
        && let Some(note) = rt
            .host
            .session
            .conv
            .turns()
            .last()
            .and_then(|t| t["media"].as_str())
    {
        ui.notice(note);
    }
    ui.send_status(rt, false, StatusUpdate::Background);
    #[cfg(feature = "voice")]
    if let Err(e) = ui.voice.speak(rt, kind == "spoken", &reply, &cancel) {
        ui.notice(format!("Voice: {e}"));
    }
    if !literal && !cancel.load(Ordering::Acquire) && rt.retitle(None, &cancel).is_some() {
        ui.send_status(rt, false, StatusUpdate::Background);
    }
    Ok(())
}
fn slash(rt: &mut Runtime, ui: &mut Terminal, text: &str) -> Result<()> {
    let (cmd, arg) = text
        .split_once(char::is_whitespace)
        .map(|(k, v)| (k, v.trim()))
        .unwrap_or((text, ""));
    let cancel = ui.cancel.clone();
    match cmd {
        "/quit" | "/exit" => {
            ui.stopping = true;
            ui.emit(json!({"type":"exit"}));
        }
        "/status" => {
            let (model, spotify) =
                service_status(&rt.host.gateway, rt.selected.as_deref(), &cancel);
            ui.emit(json!({"type":"status","session_id":rt.host.session.conv.sid,"title":rt.host.session.conv.meta["title"],"model":model["name"].as_str().unwrap_or("unreachable"),
                "context_pct":rt.context_estimate().percent,"time_format":rt.host.p.text("chat","time_format","12h"),"spotify_linked":spotify["linked"].as_bool(),
                "gateway":rt.host.gateway.server(),"media_dir":rt.host.session.media_dir(),"config_file":rt.host.p.config.join("config.toml"),"audit_file":rt.host.p.state.join("audit.jsonl")}));
        }
        "/usage" => match rt.host.gateway.usage(&cancel) {
            Ok(v) => ui.emit(json!({"type":"status","usage":v})),
            Err(e) => ui.emit(json!({"type":"status","usage_text":e})),
        },
        "/context" => ui.notice(rt.context_estimate().report),
        "/tasks" => ui.notice(tasks_said(rt.host.local.tasks(), arg)),
        "/compact" if rt.fold_count().is_none() => {
            ui.notice("Nothing to compact yet. The conversation is short.");
        }
        "/compact" => {
            ui.emit(json!({"type":"progress","phase":"compacting"}));
            if rt.compact_on_request(arg, &cancel)? {
                ui.emit(json!({"type":"compacted","summary":rt.host.session.conv.data["summary"]}));
                ui.status(rt, false);
            } else {
                ui.notice(const { TEXTS.at("compaction").at("too_little").words() });
            }
        }
        "/spotify" => {
            let action = arg
                .split_whitespace()
                .next()
                .unwrap_or("status")
                .to_ascii_lowercase();
            if !matches!(action.as_str(), "status" | "login" | "logout") {
                ui.notice("Usage: /spotify [status | login | logout]");
                return Ok(());
            }
            let response = account::query(&rt.host.p, "spotify", &action, &cancel)?;
            ui.notice(response.human);
            if response.code == 0
                && let Some(linked) = response.data["linked"].as_bool()
            {
                ui.emit(json!({"type":"status","spotify_linked":linked}));
            }
        }
        #[cfg(feature = "voice")]
        "/wake" => match arg.to_ascii_lowercase().as_str() {
            "on" | "start" => {
                ensure!(ui.voice.enabled(), "Voice is disabled (--no-voice).");
                if ui.voice.listening() {
                    ui.notice("Wake-word listening is already active.");
                    return Ok(());
                }
                let id = jarvis_engine::conversation::id();
                ui.emit(json!({"type":"notice","text":crate::audio::DISCLOSURE,"disclosure":id}));
                while let Ok(event) = ui.rx.recv() {
                    if event["type"] == "displayed" && event["id"] == id {
                        ui.voice.toggle(rt, true)?;
                        ui.emit(ui.voice.status());
                        break;
                    }
                    if matches!(field(&event, "type"), "exit" | "cancel" | "interrupt") {
                        ui.defer(event);
                        break;
                    }
                    ui.defer(event);
                }
            }
            "off" | "stop" => {
                ui.voice.close();
                ui.notice("Wake-word listening stopped.");
                ui.emit(ui.voice.status());
            }
            _ => ui.notice(format!(
                "Wake listening: {} (use /wake on or /wake off)",
                if ui.voice.listening() {
                    "listening"
                } else {
                    "off"
                }
            )),
        },
        #[cfg(not(feature = "voice"))]
        "/wake" => ui.notice("Wake listening: off (voice component unavailable)"),
        "/model" => {
            let models = account::models(&rt.host.gateway, &cancel)?;
            let names: Vec<_> = models.iter().map(|m| field(m, "id").to_owned()).collect();
            if let Some(name) = ui.choose(false, "Model", &names) {
                rt.vision = models
                    .iter()
                    .find(|m| m["id"] == name)
                    .is_some_and(|m| m["vision"] != false);
                rt.context = models
                    .iter()
                    .find(|m| m["id"] == name)
                    .and_then(|m| m["context_length"].as_u64())
                    .unwrap_or(49152)
                    .clamp(1024, 1048576) as usize;
                rt.selected = Some(name.clone());
                rt.host.model = name;
                ui.send_status(rt, false, StatusUpdate::ModelSelected);
            }
        }
        "/effort" | "set:time_format" | "set:number_format" | "set:while_working" => {
            let (section, key, choices) = choice_setting(cmd);
            let choice = if arg.is_empty() {
                let Some(s) = ui.choose(
                    false,
                    cmd,
                    &choices.iter().map(|s| s.to_string()).collect::<Vec<_>>(),
                ) else {
                    return Ok(());
                };
                s
            } else {
                arg.to_ascii_lowercase()
            };
            ensure!(choices.contains(&choice.as_str()), "Unknown setting");
            rt.host
                .p
                .set_text(section, key, &choice)
                .map_err(anyhow::Error::msg)?;
            let label = setting_label(key, &choice);
            if key == "effort" {
                rt.effort = choice;
            }
            ui.send_status(rt, false, StatusUpdate::Saved(label));
        }
        "/rename" => {
            ensure!(!arg.is_empty(), "Use /rename followed by a name");
            rename(rt, arg)?;
            ui.status(rt, false);
        }
        "/resume" | "/clear" => {
            let mut prefix = arg.to_owned();
            if cmd == "/resume" && arg.is_empty() {
                let rows = sessions::list(&rt.host.p, &rt.host.folder)?;
                if rows.is_empty() {
                    ui.notice("No saved sessions here.");
                    return Ok(());
                }
                let choices = sessions::resume_labels(
                    &rows,
                    rt.host.p.text("chat", "time_format", "12h"),
                    rt.host.p.text("chat", "number_format", "comma"),
                );
                let Some(choice) = ui.choose(false, "Resume", &choices) else {
                    return Ok(());
                };
                let index = choices
                    .iter()
                    .position(|label| label == &choice)
                    .context("Unknown session")?;
                prefix = field(&rows[index], "session_id").to_owned();
            }
            let next = Session::terminal(
                &rt.host.p,
                &rt.host.folder,
                &rt.effort,
                (cmd == "/resume").then_some(prefix.as_str()),
            )?;
            let model = rt.host.model.clone();
            let vision = rt.vision;
            let selected = rt.selected.clone();
            let context = rt.context;
            #[cfg(feature = "voice")]
            {
                ui.voice.close();
                ui.emit(ui.voice.status());
            }
            *rt = host::open(
                rt.host.p.clone(),
                rt.host.folder.clone(),
                "interactive",
                &rt.mode,
                &rt.effort,
                next,
            )?;
            rt.host.model = model;
            rt.vision = vision;
            rt.selected = selected;
            rt.context = context;
            ensure!(rt.active(), "Sign-in or session changed");
            ui.status(rt, true);
            if let Some(text) = &rt.host.session.notice {
                ui.notice(text);
            }
        }
        _ => ui.notice(UNKNOWN_COMMAND),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn wake_without_an_explicit_start_or_stop_is_only_a_status_query() {
        let tmp = tempfile::tempdir().unwrap();
        let state = tmp.path().join("state");
        let folder = tmp.path().join("project");
        std::fs::create_dir(&folder).unwrap();
        let folder = storage::canonical(&folder).unwrap();
        std::fs::create_dir(&state).unwrap();
        crate::profile::atomic(&state.join("tester-auth.json"),json!({"server":"http://127.0.0.1:1","access_token":"fixture","refresh_token":"test","expires_at":9000000000.0,"login_id":"fixed"}).to_string().as_bytes()).unwrap();
        jarvis_local::trust(&folder, &state).unwrap();
        let p = Profile {
            state,
            cache: tmp.path().join("cache"),
            config: tmp.path().join("config"),
            settings: Default::default(),
        };
        let conv = Session::new(&folder, "low");
        let mut rt = host::open(p, folder, "interactive", "ask", "low", conv).unwrap();
        let (tx, updates) = mpsc::channel();
        let (relay, rx) = mpsc::channel();
        let mut ui = Terminal {
            tx,
            relay: relay.clone(),
            rx,
            cancel: Arc::new(AtomicBool::new(false)),
            pending: Default::default(),
            stopping: false,
            live: Arc::new(Mutex::new(LiveSnapshot::default())),
            #[cfg(feature = "voice")]
            voice: crate::audio::Voice::new(false, relay.clone()),
        };
        drop(relay);
        slash(&mut rt, &mut ui, "/wake").unwrap();
        let event = updates.try_recv().unwrap();
        assert!(field(&event, "text").starts_with("Wake listening: off"));
        assert!(!field(&event, "text").contains("Speech bursts"));
        #[cfg(feature = "voice")]
        {
            slash(&mut rt, &mut ui, "/wake stop").unwrap();
            assert!(slash(&mut rt, &mut ui, "/wake start").is_err());
        }
    }
}
