//! Native, side-by-side Jarvis client.
mod account;
mod acp;
mod agent;
#[cfg(feature = "voice")]
mod audio;
mod interactive;
mod sessions;
use std::io::{self, IsTerminal, Read};
mod memory;
mod profile;
mod storage;
mod tools;
use anyhow::Result;
use clap::{CommandFactory, Parser, Subcommand};
use profile::Profile;
use serde_json::{Value, json};
use std::path::PathBuf;
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
};
use std::{env, process::ExitCode};
#[derive(Parser)]
#[command(
    name = "jarvis",
    bin_name = "jarvis",
    version,
    disable_help_subcommand = true,
    about = "Jarvis cross-platform CLI and inline terminal UI.",
    after_help = "Managed installations also support migrate and rollback. Use uninstall --yes to remove the native install and keep your profile."
)]
struct Args {
    /// Emit one JSON line for scripts.
    #[arg(long, global = true)]
    agent: bool,
    /// Inspect files without making changes or running commands.
    #[arg(long, global = true)]
    read_only: bool,
    /// Run a single request, optionally followed by piped text.
    #[arg(short='p',long="print",num_args=0..=1,default_missing_value="",value_name="TEXT")]
    print: Option<String>,
    /// Choose a conversation or resume an exact ID or unique prefix.
    #[arg(short='r',long,num_args=0..=1,default_missing_value="",value_name="ID")]
    resume: Option<String>,
    /// Continue the latest conversation in this folder.
    #[arg(short = 'c', long = "continue", conflicts_with = "resume")]
    latest: bool,
    /// Choose thinking effort for this session.
    #[arg(long,global=true,value_parser=["none","low","medium","high"])]
    effort: Option<String>,
    /// Skip local permission prompts for this session.
    #[arg(long, global = true, conflicts_with = "read_only")]
    yolo: bool,
    /// Also permit repeated local commands and edits, even from outside sources.
    #[arg(long,conflicts_with_all=["read_only","yolo"])]
    yolofr: bool,
    /// Disable microphone input and spoken replies.
    #[arg(long)]
    no_voice: bool,
    /// Start with hands-free listening enabled.
    #[arg(long, conflicts_with = "no_voice")]
    listen: bool,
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
    /// Show removal instructions or clear the local sign-in.
    Uninstall {
        #[arg(long)]
        yes: bool,
        #[arg(long)]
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
impl agent::Interaction for Console {
    fn emit(&mut self, event: Value) {
        if !self.agent && event["type"] == "notice" {
            eprintln!("{}", event["text"].as_str().unwrap_or_default());
        }
    }
    fn approve(&mut self, q: Value) -> String {
        if self.agent || !io::stdin().is_terminal() {
            return "deny".into();
        }
        let text = q["text"].as_str().unwrap_or("");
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
    if !matches!(mode, "yolo" | "yolofr") && !jarvis_local::is_trusted(&folder, &p.state) {
        if agent || !storage::confirm(&format!("Trust folder {}?", folder.display())) {
            return Ok(Reply::error(
                2,
                "This project must be trusted in the terminal first.",
            ));
        }
        jarvis_local::trust(&folder, &p.state).map_err(anyhow::Error::msg)?;
    }
    let effort = args.effort.clone().unwrap_or_else(|| p.effort().into());
    let conv = sessions::Conversation::new(&folder, &effort);
    let mut runtime = match agent::Runtime::open(p, folder, "one-shot", mode, &effort, conv) {
        Ok(rt) => rt,
        Err(e) => return Ok(Reply::error(2, format!("jarvis: {e}"))),
    };
    let result = runtime.turn(&words, cancel, &mut Console { agent });
    let code = u8::from(result.is_err());
    let reply = result.unwrap_or_else(|e| e.to_string());
    let mut payload = json!({"reply":reply,"server":runtime.gateway.server(),"outcome":runtime.outcome,"tool_outcomes":runtime.receipts,"checks":runtime.checks});
    if code != 0 {
        payload["error"] = json!(reply);
    }
    let mut answer = Reply::fields(code, reply, payload);
    answer.err = code != 0;
    Ok(answer)
}
fn dispatch(mut args: Args, agent: bool) -> Result<Reply> {
    let name = args.name();
    if agent && matches!(name, "jarvis" | "acp" | "login" | "listen") {
        return Ok(Reply::error(
            2,
            format!("`{name}` is interactive and does not support --agent."),
        ));
    }
    if args.print.is_some() && args.action.is_some() {
        return Ok(Reply::error(2, "use -p on its own, without a subcommand"));
    }
    if args.yolofr && args.action.is_some() && name != "listen" {
        return Ok(Reply::error(
            2,
            "use --yolofr alone for a local CLI session, listen or -p",
        ));
    }
    if name == "listen" && args.no_voice {
        return Ok(Reply::error(2, "Voice is disabled (--no-voice)."));
    }
    if name == "acp" {
        if args.folder.is_some()
            || args.resume.is_some()
            || args.latest
            || args.no_voice
            || args.listen
        {
            return Ok(Reply::error(
                2,
                "The editor selects the session and folder. Voice options do not apply to ACP.",
            ));
        }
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
    if let Some(path) = &args.folder
        && !path.is_dir()
    {
        return Ok(Reply::error(
            2,
            format!("not a project folder: {}", path.display()),
        ));
    }
    let Some(action) = args.action.take() else {
        let folder = storage::canonical(&args.folder.clone().unwrap_or(env::current_dir()?))?;
        if args.print.is_some()
            || (!io::stdin().is_terminal() && args.resume.is_none() && !args.latest && !args.listen)
        {
            return one_shot(p, folder, &args, agent, &cancel);
        }
        let pending = jarvis_distribution::startup_update();
        let reply = interactive::run(p, folder, &args)?;
        if let Some(check) = pending {
            match check.finish() {
                Ok(Some(message)) => eprintln!("{message}"),
                Ok(None) => {}
                Err(err) => eprintln!("Jarvis update skipped. {err}"),
            }
        }
        return Ok(reply);
    };
    match action {
        Action::Acp { .. } => unreachable!(),
        Action::Update if jarvis_distribution::managed() => {
            let update = jarvis_distribution::manual_update()?;
            Ok(Reply::fields(
                0,
                update.message,
                json!({"updated":update.updated,"build":update.build}),
            ))
        }
        Action::Update => Ok(Reply::fields(
            0,
            "Use a managed installation for updates.",
            json!({"updated":false,"instruction":"For automatic updates, install Jarvis from CLI & ACP on Jarvis Web."}),
        )),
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
        Action::Help => Ok(Reply::message(0, Args::command().render_help().to_string())),
        Action::Server { url, reset } => p
            .server_command(url.as_deref(), reset)
            .map_err(anyhow::Error::msg),
        Action::Tools => Ok(tools::listing(&p, args.read_only)),
        Action::Trust { remove } => storage::trust(&p, remove.as_deref()),
        Action::Memory(opts) => opts.run(&p, agent),
        Action::Archive { output } => storage::archive(&p, &output),
        Action::Forget { everything } => storage::forget(&p, everything),
        Action::Uninstall { yes, purge_state } => storage::uninstall(
            &p,
            yes,
            purge_state,
            "Remove the standalone jarvis-rs executable.",
        ),
    }
}
fn main() -> ExitCode {
    if jarvis_distribution::handle_probe(env!("CARGO_PKG_VERSION")) {
        return ExitCode::SUCCESS;
    }
    let mut raw: Vec<_> = env::args_os().skip(1).collect();
    let agent = raw.iter().any(|a| a == "--agent")
        || env::var("JARVIS_AGENT_FORMAT").is_ok_and(|v| {
            matches!(
                v.trim().to_ascii_lowercase().as_str(),
                "1" | "yes" | "on" | "true"
            )
        });
    raw.retain(|v| v != "--agent");
    let head = raw.first().and_then(|s| s.to_str()).unwrap_or("jarvis");
    if !agent && matches!(head, "chat" | "ask") {
        return Reply::error(2,"Tip: just run jarvis to open the interactive terminal, or jarvis -p for a one-shot request.").emit(head,false);
    }
    let args = match Args::try_parse_from(
        std::iter::once(std::ffi::OsStr::new("jarvis")).chain(raw.iter().map(|x| x.as_os_str())),
    ) {
        Ok(args) => args,
        Err(e) => {
            return if e.exit_code() == 0 {
                Reply::message(0, e.to_string())
            } else {
                Reply::error(2, e.to_string())
            }
            .emit(head, agent);
        }
    };
    let name = args.name();
    dispatch(args, agent)
        .unwrap_or_else(|e| Reply::error(1, e.to_string()))
        .emit(name, agent)
}
