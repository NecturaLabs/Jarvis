//! The program `jarvis-tools`. `jarvis_host/toolprogram.py` starts it with a private socket.

use std::{path::Path, process::ExitCode, sync::Arc};

use anyhow::Context as _;
use jarvis_tools::{PROTOCOL, serve};
use jarvis_tools_spotify::world::Computer;
use jarvis_tools_web::wire::System;
use rustls::{
    RootCertStore,
    pki_types::{CertificateDer, pem::PemObject as _},
};

fn main() -> ExitCode {
    let (version, sources) = (env!("CARGO_PKG_VERSION"), env!("JARVIS_SOURCES"));
    if let Some(done) = jarvis_program::begin("jarvis-tools", version, PROTOCOL, sources) {
        return done;
    }
    let served = serve("/proc/net", Arc::new(Computer::default()), |certificates| {
        Ok(Arc::new(System::new(authorities(certificates)?)?))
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

/// The certificate authorities in a PEM file: the ones Python trusts.
fn authorities(file: &Path) -> anyhow::Result<RootCertStore> {
    let mut roots = RootCertStore::empty();
    for certificate in CertificateDer::pem_file_iter(file).context("no certificate authorities")? {
        roots
            .add(certificate.context("an unreadable certificate authority")?)
            .context("an unusable certificate authority")?;
    }
    anyhow::ensure!(!roots.is_empty(), "no certificate authorities");
    Ok(roots)
}
