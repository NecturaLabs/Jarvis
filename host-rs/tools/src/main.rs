//! The program `jarvis-tools`. `jarvis_host/toolprogram.py` starts it with a private socket.

use std::{path::Path, process::ExitCode, sync::Arc};

use anyhow::Context as _;
use jarvis_tools::{PROTOCOL, serve};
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
    let served = serve("/proc/net", |certificates| {
        Ok(Arc::new(System::new(authorities(certificates)?)?))
    });
    match served {
        Ok(()) => ExitCode::SUCCESS,
        // The outermost words are this program's own, and what caused it may name a file.
        Err(error) => jarvis_program::failed(&error.to_string()),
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
