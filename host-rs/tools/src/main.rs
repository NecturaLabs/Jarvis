//! The program `jarvis-tools`. `jarvis_host/toolprogram.py` starts it with a private socket.

use std::{path::Path, sync::Arc};

use anyhow::Context as _;
use jarvis_tools::{PROTOCOL, serve};
use jarvis_tools_web::wire::System;
use rustls::{
    RootCertStore,
    pki_types::{CertificateDer, pem::PemObject as _},
};

fn main() -> anyhow::Result<()> {
    let mut args = std::env::args().skip(1);
    match args.next().as_deref() {
        None => {}
        Some("--version") => {
            println!(
                "jarvis-tools {} protocol {PROTOCOL}",
                env!("CARGO_PKG_VERSION")
            );
            return Ok(());
        }
        Some(_) => anyhow::bail!("Jarvis starts this program, with a socket to it"),
    }
    serve("/proc/net", |certificates| {
        Ok(Arc::new(System::new(authorities(certificates)?)?))
    })
}

/// The certificate authorities in a PEM file: the ones Python trusts.
fn authorities(file: &Path) -> anyhow::Result<RootCertStore> {
    let mut roots = RootCertStore::empty();
    for certificate in CertificateDer::pem_file_iter(file).context("no certificate authorities")? {
        roots.add(certificate?)?;
    }
    anyhow::ensure!(!roots.is_empty(), "no certificate authorities");
    Ok(roots)
}
