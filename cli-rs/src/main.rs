//! Native, side-by-side Jarvis client.
mod memory;
mod profile;
mod storage;
mod tools;
use anyhow::Result;
use clap::{Parser, Subcommand};
use profile::Profile;
use serde_json::{Value, json};
use std::path::PathBuf;
use std::{env, process::ExitCode};
#[derive(Parser)]
#[command(
    name = "jarvis",
    bin_name = "jarvis",
    version,
    disable_help_subcommand = true,
    about = "Jarvis cross-platform CLI and inline terminal UI."
)]
struct Args {
    /// Emit one JSON line for scripts.
    #[arg(long, global = true)]
    agent: bool,
    /// Inspect files without making changes or running commands.
    #[arg(long, global = true)]
    read_only: bool,
    #[command(subcommand)]
    action: Action,
}
#[derive(Subcommand)]
enum Action {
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
fn dispatch(args: Args, agent: bool) -> Result<Reply> {
    let mut p = Profile::open().map_err(anyhow::Error::msg)?;
    match args.action {
        Action::Server { url, reset } => p
            .server_command(url.as_deref(), reset)
            .map_err(anyhow::Error::msg),
        Action::Tools => Ok(tools::listing(&p, args.read_only)),
        Action::Trust { remove } => storage::trust(&p, remove.as_deref(), None),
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
    let name = raw
        .iter()
        .filter_map(|arg| arg.to_str())
        .find(|arg| !arg.starts_with('-'))
        .unwrap_or(head);
    dispatch(args, agent)
        .unwrap_or_else(|e| Reply::error(1, e.to_string()))
        .emit(name, agent)
}
