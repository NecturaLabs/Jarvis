//! Which certificate a model server may show.

use std::{
    fs,
    path::PathBuf,
    sync::{Arc, Mutex, PoisonError},
    time::SystemTime,
};

use anyhow::Context as _;
use rustls::{
    CertificateError, ClientConfig, DigitallySignedStruct, Error, RootCertStore, SignatureScheme,
    client::{
        WebPkiServerVerifier,
        danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier},
        verify_server_name,
    },
    crypto::aws_lc_rs,
    pki_types::{CertificateDer, ServerName, UnixTime, pem::PemObject as _},
    server::ParsedCertificate,
};
use tokio_rustls::TlsConnector;

/// The certificates in a file of the owner's or the standard ones, read again when it changes.
pub struct Trust {
    file: PathBuf,
    read: Mutex<Option<(SystemTime, TlsConnector)>>,
}

impl Trust {
    pub fn new(file: PathBuf) -> Self {
        Self {
            file,
            read: Mutex::default(),
        }
    }

    pub fn connector(&self) -> anyhow::Result<TlsConnector> {
        let changed = fs::metadata(&self.file)?.modified()?;
        let mut read = self.read.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some((then, connector)) = &*read
            && *then == changed
        {
            return Ok(connector.clone());
        }
        let certificates = CertificateDer::pem_file_iter(&self.file)
            .and_then(Iterator::collect::<Result<Vec<_>, _>>)
            .context("could not read the certificates")?;
        let connector = TlsConnector::from(Arc::new(trusting(certificates)?));
        *read = Some((changed, connector.clone()));
        Ok(connector)
    }
}

fn trusting(certificates: Vec<CertificateDer<'static>>) -> anyhow::Result<ClientConfig> {
    let mut roots = RootCertStore::empty();
    for certificate in &certificates {
        roots.add(certificate.clone())?;
    }
    let provider = Arc::new(aws_lc_rs::default_provider());
    let chains =
        WebPkiServerVerifier::builder_with_provider(Arc::new(roots), Arc::clone(&provider));
    let verifier = Known {
        chains: chains.build()?,
        certificates,
    };
    let mut config = ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()?
        .dangerous() // `Known` asks for no less than the usual check, but for who signed
        .with_custom_certificate_verifier(Arc::new(verifier))
        .with_no_client_auth();
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(config)
}

/// The usual check, which also takes one of the certificates themselves from a server. A certificate
/// that a server signed for itself mostly says that it may sign others, too, and the usual check
/// takes no such one from a server. Python's does.
#[derive(Debug)]
struct Known {
    chains: Arc<WebPkiServerVerifier>,
    certificates: Vec<CertificateDer<'static>>,
}

impl ServerCertVerifier for Known {
    fn verify_server_cert(
        &self,
        shown: &CertificateDer<'_>,
        between: &[CertificateDer<'_>],
        name: &ServerName<'_>,
        ocsp: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, Error> {
        let checked = self
            .chains
            .verify_server_cert(shown, between, name, ocsp, now);
        // These two are found only after its dates are.
        let is_about_who_signed = match &checked {
            Err(Error::InvalidCertificate(CertificateError::UnknownIssuer)) => true,
            Err(Error::InvalidCertificate(CertificateError::Other(why))) => {
                let why = why.0.downcast_ref::<webpki::Error>();
                why == Some(&webpki::Error::CaUsedAsEndEntity)
            }
            _ => false,
        };
        if is_about_who_signed && self.certificates.iter().any(|known| known == shown) {
            verify_server_name(&ParsedCertificate::try_from(shown)?, name)?;
            return Ok(ServerCertVerified::assertion());
        }
        checked
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        shown: &CertificateDer<'_>,
        signed: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        self.chains.verify_tls12_signature(message, shown, signed)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        shown: &CertificateDer<'_>,
        signed: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        self.chains.verify_tls13_signature(message, shown, signed)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.chains.supported_verify_schemes()
    }
}
