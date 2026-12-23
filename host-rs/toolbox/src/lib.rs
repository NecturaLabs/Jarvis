//! Jarvis's tools in the process that asks for them.

pub mod answer;
pub mod documents;
pub mod memory;

use std::{path::PathBuf, process::ExitCode, sync::Arc};

use jarvis_system::scope::Runner;
use jarvis_tools_media::bridge;
use jarvis_tools_pc::apart;
use jarvis_tools_processes::Pc;
use jarvis_tools_spotify::world::World;

/// What the tools need of the computer, next to the network.
pub struct Place {
    /// Where Linux lists this PC's own networks.
    pub networks: PathBuf,
    pub world: Arc<dyn World>,
    pub runner: Arc<dyn Runner>,
    pub pc: Arc<dyn Pc>,
    /// This program, which starts itself for what [`helped`] does.
    pub program: PathBuf,
}

/// Does what the program starts itself for, when the command line says so: `bridge <folder> <port>
/// <socket>` in the sandbox of a download, and `match` for the regular expression of a search.
pub fn helped() -> Option<ExitCode> {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let (ran, failed) = match args[..] {
        ["bridge", folder, port, socket] => {
            let port = port.parse().ok();
            let ran =
                port.and_then(|port| bridge::run(folder.as_ref(), port, socket.as_ref()).ok());
            (ran, "the bridge of a download could not run")
        }
        [apart::COMMAND] => {
            let ran = apart::run().ok().map(|()| ExitCode::SUCCESS);
            (ran, "the matcher of a search could not go on")
        }
        _ => return None,
    };
    Some(ran.unwrap_or_else(|| jarvis_program::failed(failed)))
}
