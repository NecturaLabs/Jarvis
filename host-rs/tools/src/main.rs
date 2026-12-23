//! The program `jarvis-tools`. `jarvis_host/toolprogram.py` starts it with a private socket.

use std::{process::ExitCode, sync::Arc};

use jarvis_tools::{PROTOCOL, Place, helped, serve};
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
    let served = serve(Place::here("/proc/self/exe", None), |certificates| {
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
