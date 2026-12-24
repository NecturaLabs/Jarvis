//! Native, side-by-side Jarvis client.
mod account;
mod acp;

#[cfg(feature = "voice")]
mod audio;

mod callers;
mod help;
mod host;
mod interactive;
#[cfg(test)]
#[path = "../tests/support/gateway.rs"]
mod scripted;
mod sessions;
mod settings;
use std::io::{self, IsTerminal, Read};
mod memory;
mod profile;
#[cfg(all(test, unix))]
#[path = "../tests/program/mod.rs"]
mod program;
mod project;
mod storage;
mod tools;
use anyhow::Result;
use clap::{Parser, Subcommand};
use jarvis_contracts::EFFORTS;
use profile::Profile;
use serde_json::{Value, json};
use std::path::PathBuf;
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
};
use std::{env, process::ExitCode};
pub(crate) fn display_version() -> &'static str {
    static VERSION: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    VERSION.get_or_init(|| {
        option_env!("JARVIS_BUILD_NUMBER")
            .filter(|n| !n.is_empty() && n.bytes().all(|b| b.is_ascii_digit()) && *n != "0")
            .map_or_else(|| env!("CARGO_PKG_VERSION").into(), |n| format!("b{n}"))
    })
}
#[derive(Parser)]
#[command(
    name = "jarvis",
    bin_name = "jarvis",
    version = display_version(),
    disable_help_subcommand = true,
    args_override_self = true
)]
struct Args {
    /// Inspect files without making changes or running commands.
    #[arg(long)]
    read_only: bool,
    /// Run a single request, optionally followed by piped text.
    #[arg(short='p',long="print",num_args=0..=1,default_missing_value="",value_name="TEXT")]
    print: Option<String>,
    /// Choose a conversation or resume an exact ID or unique prefix.
    #[arg(short='r',long,num_args=0..=1,default_missing_value="",value_name="ID")]
    resume: Option<String>,
    /// Continue the latest conversation in this folder.
    #[arg(short = 'c', long = "continue")]
    latest: bool,
    /// Choose thinking effort for this session.
    #[arg(long,value_parser=EFFORTS.map(|(effort, _)| effort))]
    effort: Option<String>,
    /// Skip local permission prompts for this session.
    #[arg(long)]
    yolo: bool,
    /// Also permit repeated local commands and edits, even from outside sources.
    #[arg(long)]
    yolofr: bool,
    /// Disable microphone input and spoken replies.
    #[arg(long)]
    no_voice: bool,
    /// Start with hands-free listening enabled.
    #[arg(long)]
    listen: bool,
    /// Let the people in a call talk to Jarvis, and nobody else, until it ends.
    #[arg(long)]
    pc_audio: bool,
    /// Set the project directory.
    #[arg(long)]
    folder: Option<PathBuf>,
    #[command(subcommand)]
    action: Option<Action>,
}
#[derive(Subcommand)]
enum Action {
    /// Serve the editor protocol over standard input and output.
    Acp {
        #[arg(long)]
        coding: bool,
        #[arg(long)]
        read_only: bool,
        #[arg(long)]
        yolo: bool,
        #[arg(long,value_parser=EFFORTS.map(|(effort, _)| effort))]
        effort: Option<String>,
    },
    /// Start a hands-free conversation.
    Listen {
        #[arg(long)]
        no_speak: bool,
    },
    /// Check for a newer installed release.
    Update,
    /// Sign in with a device code.
    Login {
        #[arg(long)]
        server: Option<String>,
        #[arg(long)]
        if_needed: bool,
    },
    /// Revoke the local device sign-in.
    Logout,
    /// Show token and transfer limits.
    Usage,
    /// Inspect the active account and model.
    Status {
        #[arg(long)]
        json: bool,
    },
    /// Check client configuration, connectivity and VAD cache.
    Doctor,
    /// Show the gateway model.
    Model,
    /// Connect or disconnect Spotify on the signed-in account.
    Spotify {
        #[arg(default_value="status",value_parser=["status","login","logout"])]
        action: String,
    },
    /// Check wake availability or verify the public voice activity detector.
    Wake {
        #[arg(default_value="status",value_parser=["status","test"])]
        action: String,
    },
    /// Show command help.
    Help,
    /// List tools enabled by this client.
    Tools,
    /// Inspect trusted project folders, or revoke trust.
    Trust {
        #[arg(long)]
        remove: Option<PathBuf>,
    },
    /// Export local conversations, history and audit records.
    Archive { output: PathBuf },
    /// Remove conversations, history and audit records.
    Forget {
        #[arg(long)]
        everything: bool,
    },
    /// List, search, correct or remove local memories.
    Memory(memory::Memory),
    /// Show removal instructions.
    Uninstall {
        #[arg(long)]
        yes: bool,
        /// Of earlier releases; refused, so that a script does not half succeed.
        #[arg(long, hide = true)]
        purge_state: bool,
    },
    /// Show, set, or reset the gateway for the next login.
    Server {
        url: Option<String>,
        #[arg(long)]
        reset: bool,
    },
}
struct Reply {
    code: u8,
    human: String,
    data: Value,
    err: bool,
}
impl Reply {
    fn fields(code: u8, human: impl Into<String>, data: Value) -> Self {
        Self {
            code,
            human: human.into(),
            data,
            err: false,
        }
    }
    fn message(code: u8, msg: impl Into<String>) -> Self {
        let msg = msg.into();
        Self::fields(code, &msg, json!({"output":msg.trim()}))
    }
    fn error(code: u8, msg: impl Into<String>) -> Self {
        let msg = msg.into();
        Self {
            code,
            err: true,
            data: json!({"error":msg.trim()}),
            human: msg,
        }
    }
    fn emit(mut self, name: &str, agent: bool) -> ExitCode {
        if agent {
            self.data["command"] = json!(name);
            self.data["ok"] = json!(self.code == 0);
            self.data["exit"] = json!(self.code);
            println!("{}", self.data);
        } else if !self.human.is_empty() {
            if !matches!(name, "print" | "jarvis" | "acp")
                && !self.human.starts_with('{')
                && let Some(width) = jarvis_terminal::output_width()
            {
                self.human = jarvis_terminal::command_output(&self.human, width);
            }
            if self.err {
                eprintln!("{}", self.human.trim_end())
            } else {
                println!("{}", self.human.trim_end())
            }
        }
        ExitCode::from(self.code)
    }
}
impl Args {
    fn invalid_options(&mut self) -> Option<String> {
        let command = self.name();
        let problem = if self.pc_audio
            && (self.action.is_some()
                || self.print.is_some()
                || self.resume.is_some()
                || self.folder.is_some()
                || self.latest
                || self.read_only
                || self.yolo
                || self.yolofr
                || self.no_voice
                || self.listen)
        {
            "use --pc-audio on its own. Only --effort can go with it."
        } else if self.yolofr
            && (self.read_only || self.yolo || !matches!(command, "jarvis" | "listen" | "print"))
        {
            "use --yolofr alone for a local CLI session, listen or -p"
        } else if self.print.is_some() && self.action.is_some() {
            "use -p on its own, without a subcommand"
        } else if command == "acp"
            && (self.resume.is_some() || self.latest || self.folder.is_some())
        {
            "the editor selects the ACP session and project folder"
        } else if command == "acp" && (self.listen || self.no_voice) {
            "voice options do not apply to ACP"
        } else if command == "acp" && self.read_only && self.yolo {
            "choose either --read-only or --yolo"
        } else if self.no_voice && (self.listen || command == "listen") {
            "listening requires voice input. Remove --no-voice to listen."
        } else {
            if let Some(path) = self.folder.take().filter(|p| !p.as_os_str().is_empty()) {
                let folder = path
                    .strip_prefix("~")
                    .ok()
                    .and_then(|tail| env::home_dir().map(|home| home.join(tail)))
                    .unwrap_or_else(|| path.clone());
                if !folder.is_dir() {
                    return Some(format!(
                        "not a project folder: {}",
                        jarvis_local::display_folder(&path.to_string_lossy())
                    ));
                }
                self.folder = Some(folder);
            }
            if self.resume.is_none() || !self.latest {
                return None;
            }
            "choose either --resume or --continue"
        };
        Some(problem.to_owned())
    }
    fn mode(&self) -> &'static str {
        if self.read_only {
            "read_only"
        } else if self.yolofr {
            "yolofr"
        } else if self.yolo {
            "yolo"
        } else {
            "ask"
        }
    }
    fn name(&self) -> &'static str {
        match &self.action {
            None if self.print.is_some() => "print",
            None => "jarvis",
            Some(Action::Acp { .. }) => "acp",
            Some(Action::Listen { .. }) => "listen",
            Some(Action::Login { .. }) => "login",
            Some(Action::Logout) => "logout",
            Some(Action::Server { .. }) => "server",
            Some(Action::Usage) => "usage",
            Some(Action::Status { .. }) => "status",
            Some(Action::Model) => "model",
            Some(Action::Spotify { .. }) => "spotify",
            Some(Action::Trust { .. }) => "trust",
            Some(Action::Tools) => "tools",
            Some(Action::Wake { .. }) => "wake",
            Some(Action::Memory(_)) => "memory",
            Some(Action::Archive { .. }) => "archive",
            Some(Action::Forget { .. }) => "forget",
            Some(Action::Doctor) => "doctor",
            Some(Action::Update) => "update",
            Some(Action::Uninstall { .. }) => "uninstall",
            Some(Action::Help) => "help",
        }
    }
}
struct Console {
    agent: bool,
}
impl jarvis_engine::Interaction for Console {
    fn emit(&mut self, event: Value) {
        if !self.agent && event["type"] == "notice" {
            eprintln!("{}", event["text"].as_str().unwrap_or_default());
        }
    }
    fn approve(&mut self, q: Value) -> String {
        if self.agent || !io::stdin().is_terminal() {
            return "deny".into();
        }
        let Some(details) = storage::approval_text(&q) else {
            return "deny".into();
        };
        let text = details.as_str();
        if text.is_empty() || storage::redacted(text) != text {
            return "deny".into();
        }
        if storage::confirm(text) {
            "once"
        } else {
            "deny"
        }
        .into()
    }
}
fn one_shot(
    p: Profile,
    folder: PathBuf,
    args: &Args,
    agent: bool,
    cancel: &AtomicBool,
) -> Result<Reply> {
    let mut stdin = String::new();
    if !io::stdin().is_terminal() {
        io::stdin().read_to_string(&mut stdin)?;
    }
    let words = [args.print.as_deref().unwrap_or("").trim(), stdin.trim()]
        .into_iter()
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("\n\n");
    if words.is_empty() {
        return Ok(Reply::error(
            2,
            "jarvis: pass a prompt after -p or pipe text on stdin.",
        ));
    }
    let mode = args.mode();
    let warning = matches!(mode, "yolo" | "yolofr").then(|| help::warning(mode));
    if let Some(message) = &warning {
        if !agent {
            eprintln!("{message}");
        }
    } else if !jarvis_local::is_trusted(&folder, &p.state) {
        let label = jarvis_local::display_folder(&folder.to_string_lossy());
        let question = format!("Trust folder {label}? Jarvis may read and edit files here");
        if agent || !io::stdin().is_terminal() || !io::stderr().is_terminal() {
            let prompt = format!("{question} [y/N]: ");
            if !agent {
                print!("{prompt}");
            }
            return Ok(Reply::fields(2, "", json!({"output":prompt.trim()})));
        }
        if label != folder.to_string_lossy() || label.chars().any(char::is_control) {
            return Ok(Reply::error(
                2,
                "Cannot display the full folder path safely.",
            ));
        }
        if !storage::confirm(&format!("{question}. Trust persists across sessions.")) {
            return Ok(Reply::error(2, "Folder not trusted; exiting."));
        }
        jarvis_local::trust(&folder, &p.state).map_err(anyhow::Error::msg)?;
    }
    let effort = args.effort.clone().unwrap_or_else(|| p.effort().into());
    let conv = sessions::Session::new(&folder, &effort);
    let mut runtime = match host::open(p, folder, "one-shot", mode, &effort, conv) {
        Ok(rt) => rt,
        Err(e) => {
            let prefix = warning
                .filter(|_| agent)
                .map_or_else(String::new, |message| format!("{message}\n"));
            return Ok(Reply::error(2, format!("{prefix}jarvis: {e}")));
        }
    };
    if let Some(window) = runtime
        .host
        .gateway
        .editor_model(cancel)
        .and_then(|model| model["context_length"].as_u64())
    {
        runtime.context = window.clamp(1024, 1048576) as usize;
    }
    let prompt = args.print.as_deref().unwrap_or("").trim();
    let result = if !prompt.is_empty() && !stdin.trim().is_empty() {
        runtime.turn_parts(
            &words,
            prompt,
            &[stdin],
            Default::default(),
            cancel,
            &mut Console { agent },
        )
    } else {
        runtime.turn(&words, cancel, &mut Console { agent })
    };
    let code = u8::from(result.is_err());
    let reply = result.unwrap_or_else(|e| e.to_string());
    let mut payload = json!({"reply":reply,"server":runtime.host.gateway.server(),"outcome":runtime.outcome,"tool_outcomes":runtime.receipts,"checks":runtime.checks});
    if code != 0 {
        payload["error"] = json!(reply);
    } else if let Some(message) = warning {
        payload["warning"] = json!(message);
    }
    let mut answer = Reply::fields(code, reply, payload);
    answer.err = code != 0;
    Ok(answer)
}
fn callers_mode(p: Profile, args: &Args, cancel: &AtomicBool) -> Result<Reply> {
    if let Some(why) = callers::closed(&p) {
        return Ok(Reply::error(1, why));
    }
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        return Ok(Reply::error(2, "jarvis: --pc-audio needs a terminal."));
    }
    if p.server().0.is_some() && jarvis_gateway::saved_account(&p.state).is_err() {
        let login = account::login(&p, None, true, cancel)?;
        if login.code != 0 {
            return Ok(login);
        }
    }
    callers::run(p, args.effort.as_deref())
}
fn dispatch(mut args: Args, agent: bool) -> Result<Reply> {
    let name = args.name();
    if agent && matches!(name, "jarvis" | "acp" | "login" | "listen") {
        return Ok(Reply::error(
            2,
            format!("`{name}` is interactive and does not support --agent."),
        ));
    }
    if let Some(Action::Acp {
        read_only,
        yolo,
        effort,
        ..
    }) = &mut args.action
    {
        args.read_only |= *read_only;
        args.yolo |= *yolo;
        if effort.is_some() {
            args.effort = effort.take();
        }
    }
    if let Some(error) = args.invalid_options() {
        return Ok(Reply::error(2, format!("jarvis: {error}")));
    }
    if name == "help" {
        let mut reply = Reply::message(0, help::text(""));
        reply.human = help::human(&reply.human);
        return Ok(reply);
    }
    if name == "acp" {
        acp::run(args.mode(), args.effort)?;
        return Ok(Reply::message(0, ""));
    }
    let mut p = Profile::open().map_err(anyhow::Error::msg)?;
    let cancel = Arc::new(AtomicBool::new(false));
    if name == "login"
        || name == "print"
        || name == "listen"
        || name == "jarvis" && !io::stdin().is_terminal()
    {
        let signal = cancel.clone();
        ctrlc::set_handler(move || signal.store(true, Ordering::Release))?;
    }
    let Some(action) = args.action.take() else {
        if args.pc_audio {
            return callers_mode(p, &args, &cancel);
        }
        let folder = storage::canonical(&args.folder.clone().unwrap_or(env::current_dir()?))?;
        if args.print.is_some()
            || (!io::stdin().is_terminal() && args.resume.is_none() && !args.latest && !args.listen)
        {
            return one_shot(p, folder, &args, agent, &cancel);
        }
        if io::stdin().is_terminal()
            && io::stdout().is_terminal()
            && p.server().0.is_some()
            && jarvis_gateway::saved_account(&p.state).is_err()
        {
            // Recheck the grant inside login so a concurrent sign-in is preserved.
            let login = account::login(&p, None, true, &cancel)?;
            if login.code != 0 {
                return Ok(login);
            }
        }
        return interactive::run(p, folder, &args);
    };
    match action {
        Action::Acp { .. } | Action::Help => unreachable!(),
        Action::Update => {
            let update = if jarvis_distribution::managed() {
                jarvis_distribution::manual_update()?
            } else if let Some(result) = jarvis_distribution::web_update() {
                result?
            } else {
                let instruction = "This build has no release feed. Rebuild from source or rerun the install command from CLI & ACP on Jarvis Web.";
                return Ok(Reply::fields(
                    0,
                    instruction,
                    json!({"updated":false,"instruction":instruction}),
                ));
            };
            Ok(Reply::fields(
                0,
                update.message,
                json!({"updated":update.updated,"build":update.build}),
            ))
        }
        #[cfg(feature = "voice")]
        Action::Listen { no_speak } => audio::listen(p, &args, no_speak, &cancel),
        #[cfg(not(feature = "voice"))]
        Action::Listen { .. } => Ok(Reply::error(
            1,
            "The optional voice component is unavailable.",
        )),
        Action::Login { server, if_needed } => {
            account::login(&p, server.as_deref(), if_needed, &cancel)
        }
        Action::Logout => account::logout(&p),
        Action::Status { json } => account::status(&p, json, false, &cancel),
        Action::Doctor => account::status(&p, false, true, &cancel),
        Action::Usage => account::query(&p, "usage", "status", &cancel),
        Action::Model => account::query(&p, "model", "status", &cancel),
        Action::Spotify { action } => account::query(&p, "spotify", &action, &cancel),
        Action::Wake { action } => account::query(&p, "wake", &action, &cancel),
        Action::Server { url, reset } => p
            .server_command(url.as_deref(), reset)
            .map_err(anyhow::Error::msg),
        Action::Tools => Ok(tools::listing(&p, args.read_only)),
        Action::Trust { remove } => storage::trust(&p, remove.as_deref()),
        Action::Memory(opts) => opts.run(&p, agent),
        Action::Archive { output } => storage::archive(&p, &output),
        Action::Forget { everything } => storage::forget(&p, everything),
        Action::Uninstall { purge_state, .. } => Ok(storage::uninstall(
            &p,
            purge_state,
            "Remove the standalone executable from your installation folder.",
        )),
    }
}
fn main() -> ExitCode {
    // The sandbox mounts this same signed executable at a private fixed path.
    #[cfg(target_os = "linux")]
    if env::args_os().next().is_some_and(|arg| arg == "/worker")
        && env::current_exe().is_ok_and(|p| p == std::path::Path::new("/worker"))
    {
        return if jarvis_media::run_preview_worker().is_ok() {
            ExitCode::SUCCESS
        } else {
            ExitCode::FAILURE
        };
    }
    if jarvis_distribution::handle_probe(env!("CARGO_PKG_VERSION")) {
        return ExitCode::SUCCESS;
    }
    let mut raw: Vec<_> = env::args_os().skip(1).collect();
    let agent = raw.iter().any(|a| a == "--agent")
        || env::var("JARVIS_AGENT_FORMAT").is_ok_and(|v| {
            const ON: [&str; 4] = jarvis_contracts::CHOICES.at("agent_format_on").list();
            ON.contains(&v.trim().to_ascii_lowercase().as_str())
        });
    raw.retain(|v| v != "--agent");
    let head = raw.first().and_then(|s| s.to_str()).unwrap_or("jarvis");
    if !agent && matches!(head, "chat" | "ask") {
        return Reply::error(2, help::migration()).emit(head, false);
    }
    let args = match help::parse(&raw) {
        Ok(args) => args,
        Err(reply) => return reply.emit(head, agent),
    };
    let name = args.name();
    dispatch(args, agent)
        .unwrap_or_else(|e| Reply::error(1, e.to_string()))
        .emit(name, agent)
}
