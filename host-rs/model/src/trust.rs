//! Which certificate a model server may show.

use std::{
    fs,
    path::PathBuf,
    sync::{Arc, Mutex, PoisonError},
    time::SystemTime,
};

use anyhow::Context as _;
use jarvis_tools_web::wire::certificates;
use rustls::{
    CertificateError, ClientConfig, DigitallySignedStruct, Error, RootCertStore, SignatureScheme,
    client::{
        Resumption, WebPkiServerVerifier,
        danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier},
        verify_server_name,
    },
    crypto::{CryptoProvider, aws_lc_rs, verify_tls12_signature, verify_tls13_signature},
    pki_types::{CertificateDer, ServerName, TrustAnchor, UnixTime},
    server::ParsedCertificate,
};
use tokio_rustls::TlsConnector;
use webpki::{EndEntityCert, KeyUsage, anchor_from_trusted_cert};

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
        let certificates = certificates(&self.file).context("could not read the certificates")?;
        let connector = TlsConnector::from(Arc::new(trusting(certificates)?));
        *read = Some((changed, connector.clone()));
        Ok(connector)
    }
}

fn trusting(certificates: Vec<CertificateDer<'static>>) -> anyhow::Result<ClientConfig> {
    // One that is of no use is left out, and trusts nobody.
    let known = certificates.into_iter().filter_map(|certificate| {
        let anchor = anchor_from_trusted_cert(&certificate).ok()?.to_owned();
        Some((certificate, anchor))
    });
    let known: Vec<_> = known.collect();
    anyhow::ensure!(!known.is_empty(), "no usable certificate is in the file");
    let provider = Arc::new(aws_lc_rs::default_provider());
    let verifier = Known {
        certificates: known,
        provider: Arc::clone(&provider),
    };
    let mut config = ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()?
        .dangerous() // `Known` asks for no less than the usual check, but for who signed
        .with_custom_certificate_verifier(Arc::new(verifier))
        .with_no_client_auth();
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    config.resumption = Resumption::disabled(); // it would skip the check of the certificate
    Ok(config)
}

/// Whether a certificate is in date and says that it may sign others.
fn may_sign(certificate: &CertificateDer<'_>, now: UnixTime) -> bool {
    // The library tells it of a certificate that a server shows, once its dates are right.
    let Ok(shown) = EndEntityCert::try_from(certificate) else {
        return false;
    };
    let usage = KeyUsage::server_auth();
    let checked = shown.verify_for_usage(&[], &[], &[], now, usage, None, None);
    matches!(checked, Err(webpki::Error::CaUsedAsEndEntity))
}

/// The usual check, which also takes one of the certificates themselves from a server. A certificate
/// that a server signed for itself mostly says that it may sign others, too, and the usual check
/// takes no such one from a server. Python's does.
///
/// The usual check trusts whatever it is given, so the ones that are over or may not sign are not
/// given to it, as Python does. A certificate can be over while the file stays the same, so the dates
/// count at each connection.
#[derive(Debug)]
struct Known {
    certificates: Vec<(CertificateDer<'static>, TrustAnchor<'static>)>,
    provider: Arc<CryptoProvider>,
}

impl Known {
    fn usual(&self, roots: Vec<TrustAnchor<'static>>) -> Result<Arc<WebPkiServerVerifier>, Error> {
        let (roots, provider) = (
            Arc::new(RootCertStore { roots }),
            Arc::clone(&self.provider),
        );
        WebPkiServerVerifier::builder_with_provider(roots, provider)
            .build()
            .map_err(|_| CertificateError::UnknownIssuer.into()) // none of them may sign
    }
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
        if let Some((_, own)) = self.certificates.iter().find(|(known, _)| known == shown) {
            let checked =
                self.usual(vec![own.clone()])?
                    .verify_server_cert(shown, &[], name, ocsp, now);
            // These two are found only after its dates are.
            let is_about_who_signed = match &checked {
                Err(Error::InvalidCertificate(CertificateError::UnknownIssuer)) => true,
                Err(Error::InvalidCertificate(CertificateError::Other(why))) => {
                    let why = why.0.downcast_ref::<webpki::Error>();
                    why == Some(&webpki::Error::CaUsedAsEndEntity)
                }
                _ => false,
            };
            if !is_about_who_signed {
                return checked;
            }
            verify_server_name(&ParsedCertificate::try_from(shown)?, name)?;
            return Ok(ServerCertVerified::assertion());
        }
        let signers = self.certificates.iter();
        let signers = signers.filter(|(certificate, _)| may_sign(certificate, now));
        self.usual(signers.map(|(_, anchor)| anchor.clone()).collect())?
            .verify_server_cert(shown, between, name, ocsp, now)
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        shown: &CertificateDer<'_>,
        signed: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        let known = &self.provider.signature_verification_algorithms;
        verify_tls12_signature(message, shown, signed, known)
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        shown: &CertificateDer<'_>,
        signed: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, Error> {
        let known = &self.provider.signature_verification_algorithms;
        verify_tls13_signature(message, shown, signed, known)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        let known = &self.provider.signature_verification_algorithms;
        known.supported_schemes()
    }
}
