//! The program `jarvis-tools`. `jarvis_host/toolprogram.py` starts it with a private socket.

use std::{process::ExitCode, sync::Arc};

use jarvis_system::scope::Systemd;
use jarvis_tools::{PROTOCOL, Place, helped, serve};
use jarvis_tools_spotify::world::Computer;
use jarvis_tools_web::wire::{System, authorities};

fn main() -> ExitCode {
    // Before `begin`, which takes no commands: these come from the program itself.
    if let Some(done) = helped() {
        return done;
    }
    let (version, sources) = (env!("CARGO_PKG_VERSION"), env!("JARVIS_SOURCES"));
    if let Some(done) = jarvis_program::begin("jarvis-tools", version, PROTOCOL, sources) {
        return done;
    }
    let place = Place {
        networks: "/proc/net".into(),
        world: Arc::new(Computer::default()),
        runner: Arc::new(Systemd),
        pc: Arc::new(jarvis_tools_processes::Computer),
        program: "/proc/self/exe".into(),
    };
    let served = serve(place, |certificates| {
        // The ones Python trusts.
        let roots = authorities(certificates).map_err(anyhow::Error::msg)?;
        Ok(Arc::new(System::new(roots)?))
    });
    match served {
        Ok(()) => ExitCode::SUCCESS,
        // Only a sentence of this program's own is logged: what caused it may name a file.
        Err(error) => {
            let why = error.downcast_ref::<&'static str>();
            jarvis_program::failed(why.copied().unwrap_or("something unexpected"))
        }
    }
}
