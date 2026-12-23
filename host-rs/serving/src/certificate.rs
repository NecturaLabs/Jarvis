//! The certificate a site makes for itself with `--https`, kept in its folder until it runs out.

use std::{
    net::{IpAddr, Ipv4Addr, Ipv6Addr},
    path::{Path, PathBuf},
    time::Duration,
};

use anyhow::Context as _;
use aws_lc_rs::rand;
use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_services::files;

use rcgen::{
    CertificateParams, DistinguishedName, DnType, IsCa, KeyPair, PKCS_ECDSA_P256_SHA256, SanType,
    SerialNumber,
};
use rustls::{
    crypto::aws_lc_rs::default_provider,
    pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime, pem::PemObject as _},
    sign::CertifiedKey,
};
use webpki::{EndEntityCert, KeyUsage, anchor_from_trusted_cert};

const DAY: Duration = Duration::from_hours(24);
const VALID: Duration = DAY.saturating_mul(365);
/// With so little left another is made.
const RENEW: Duration = DAY.saturating_mul(7);
/// For a clock that is a little late.
const EARLIER: Duration = Duration::from_mins(5);
const PEM_LINE: usize = 64;

/// The certificate in `folder` with its key, which are made when there is none for this PC and `host`
/// that lasts.
pub fn own(folder: &Path, host: &str) -> anyhow::Result<(PathBuf, PathBuf)> {
    files::private_folder(folder)?;
    let (chain, key) = (folder.join("cert.pem"), folder.join("key.pem"));
    let names = names(host)?;
    if lasts(&chain, &key, &names, UnixTime::now()).is_none() {
        make(&chain, &key, &names)?;
    }
    Ok((chain, key))
}

/// Checks that a certificate and its key can be read and belong together.
pub fn given(chain: &Path, key: &Path) -> anyhow::Result<()> {
    let chain = CertificateDer::pem_file_iter(chain)?.collect::<Result<Vec<_>, _>>()?;
    let key = PrivateKeyDer::from_pem_file(key)?;
    anyhow::ensure!(!chain.is_empty(), "the first holds no certificate");
    CertifiedKey::from_der(chain, key, &default_provider())?;
    Ok(())
}

fn names(host: &str) -> anyhow::Result<Vec<ServerName<'static>>> {
    let mut names = vec![
        ServerName::from(IpAddr::V4(Ipv4Addr::LOCALHOST)),
        ServerName::from(IpAddr::V6(Ipv6Addr::LOCALHOST)),
        ServerName::try_from("localhost")?,
    ];
    let host =
        ServerName::try_from(host.to_owned()).context("no certificate can name this host")?;
    if !names.contains(&host) {
        names.push(host);
    }
    Ok(names)
}

/// Whether the certificate is for these names and this key, now and for the days before another is
/// due.
fn lasts(chain: &Path, key: &Path, names: &[ServerName<'_>], now: UnixTime) -> Option<()> {
    let certificate = CertificateDer::from_pem_file(chain).ok()?;
    let key = PrivateKeyDer::from_pem_file(key).ok()?;
    // It is refused when the two do not belong together.
    CertifiedKey::from_der(vec![certificate.clone()], key, &default_provider()).ok()?;
    let anchors = [anchor_from_trusted_cert(&certificate).ok()?];
    let shown = EndEntityCert::try_from(&certificate).ok()?;
    let algorithms = default_provider().signature_verification_algorithms.all;
    for name in names {
        shown.verify_is_valid_for_subject_name(name).ok()?;
    }
    for at in [Duration::ZERO, RENEW] {
        let at = UnixTime::since_unix_epoch(Duration::from_secs(now.as_secs()) + at);
        let usage = KeyUsage::server_auth();
        shown
            .verify_for_usage(algorithms, &anchors, &[], at, usage, None, None)
            .ok()?;
    }
    Some(())
}

fn make(chain: &Path, key: &Path, names: &[ServerName<'_>]) -> anyhow::Result<()> {
    let mut told = CertificateParams::default();
    told.distinguished_name = DistinguishedName::new();
    told.distinguished_name
        .push(DnType::CommonName, "jarvis-webchat");
    for name in names {
        told.subject_alt_names.push(match name {
            ServerName::IpAddress(address) => SanType::IpAddress(IpAddr::from(*address)),
            name => SanType::DnsName(name.to_str().as_ref().try_into()?),
        });
    }
    let now = time::OffsetDateTime::now_utc();
    told.not_before = now - EARLIER;
    told.not_after = now + VALID;
    told.is_ca = IsCa::ExplicitNoCa;
    let mut serial = [0; 16];
    rand::fill(&mut serial).context("no random number")?;
    serial[0] &= 0x7f; // a number below zero is none
    told.serial_number = Some(SerialNumber::from_slice(&serial));
    let pair = KeyPair::generate_for(&PKCS_ECDSA_P256_SHA256)?;
    let made = told.self_signed(&pair)?;
    // The key first: one without its certificate is seen, and both are made again.
    for (path, kind, bytes) in [
        (key, "PRIVATE KEY", pair.serialized_der()),
        (chain, "CERTIFICATE", made.der()),
    ] {
        let path = path.to_str().context("a path that is no text")?;
        files::write(path, pem(kind, bytes).as_bytes(), 0o600)?;
    }
    Ok(())
}

fn pem(kind: &str, bytes: &[u8]) -> String {
    let words = BASE64_STANDARD.encode(bytes);
    let lines = words.as_bytes().chunks(PEM_LINE);
    let lines: String = lines
        .map(|line| String::from_utf8_lossy(line).into_owned() + "\n")
        .collect();
    format!("-----BEGIN {kind}-----\n{lines}-----END {kind}-----\n")
}

#[cfg(test)]
mod tests {
    use std::{fs, os::unix::fs::PermissionsExt as _};

    use jarvis_system::folder::Private;

    use super::*;

    #[test]
    fn one_is_made_once_and_again_for_another_name_or_key_or_near_its_end() {
        let place = Private::new(&std::env::temp_dir(), "jarvis-certificate-").unwrap();
        let folder = place.path().join("tls");
        let (chain, key) = own(&folder, "127.0.0.1").unwrap();
        for file in [&chain, &key] {
            assert_eq!(
                fs::metadata(file).unwrap().permissions().mode() & 0o777,
                0o600
            );
        }
        let first = fs::read(&chain).unwrap();
        own(&folder, "127.0.0.1").unwrap();
        assert_eq!(fs::read(&chain).unwrap(), first);
        own(&folder, "jarvis.example.org").unwrap();
        let second = fs::read(&chain).unwrap();
        assert_ne!(second, first);
        let names = names("jarvis.example.org").unwrap();
        let after = |days: u32| {
            let at = Duration::from_secs(UnixTime::now().as_secs()) + DAY * days;
            lasts(&chain, &key, &names, UnixTime::since_unix_epoch(at)).is_some()
        };
        assert!(after(0) && after(357));
        assert!(!after(359) && !after(366));
        // A key of another certificate.
        let other = place.path().join("other");
        let (_, theirs) = own(&other, "jarvis.example.org").unwrap();
        fs::copy(theirs, &key).unwrap();
        assert!(!after(0));
        own(&folder, "jarvis.example.org").unwrap();
        assert!(after(0));
        fs::write(&chain, "nothing").unwrap();
        own(&folder, "jarvis.example.org").unwrap();
        assert!(after(0));
    }
}
