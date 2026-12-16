//! Wire format shared by the offline packager, launcher and client.
use anyhow::{Result, bail, ensure};
use ring::{digest, signature};
use serde::{Deserialize, Serialize};
use std::io::{self, Read};

pub const TARGET: &str = env!("JARVIS_DIST_TARGET");
pub const TARGETS: [&str; 6] = [
    "x86_64-unknown-linux-musl",
    "aarch64-unknown-linux-musl",
    "x86_64-apple-darwin",
    "aarch64-apple-darwin",
    "x86_64-pc-windows-msvc",
    "aarch64-pc-windows-msvc",
];
pub const MANIFEST_LIMIT: u64 = 32 * 1024;
pub const ARCHIVE_LIMIT: u64 = 128 * 1024 * 1024;
pub const CLIENT_LIMIT: u64 = 256 * 1024 * 1024;
pub const DOC_LIMIT: u64 = 2 * 1024 * 1024;

pub fn sha256(bytes: &[u8]) -> String {
    hex::encode(digest::digest(&digest::SHA256, bytes))
}

pub fn hash_reader(mut input: impl Read) -> io::Result<String> {
    let mut ctx = digest::Context::new(&digest::SHA256);
    let mut block = [0; 64 * 1024];
    loop {
        let n = input.read(&mut block)?;
        if n == 0 {
            return Ok(hex::encode(ctx.finish()));
        }
        ctx.update(&block[..n]);
    }
}

pub(crate) fn digest_name(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}

// This value also goes into shell scripts. Restrict it to a literal HTTPS
// site and optional simple directory, with no query, fragment or user info.
pub fn check_source(source: &str) -> Result<()> {
    ensure!(
        source.starts_with("https://")
            && !source.ends_with('/')
            && source
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b".-_:/".contains(&b)),
        "expected an HTTPS distribution directory without a trailing slash"
    );
    let uri: ureq::http::Uri = source.parse()?;
    let host = uri.host().unwrap_or_default();
    ensure!(
        !host.is_empty()
            && uri
                .authority()
                .is_some_and(|s| !s.as_str().contains(':') || uri.port_u16().is_some_and(|p| p > 0))
            && !uri.path().split('/').any(|s| matches!(s, "." | "..")),
        "invalid distribution site"
    );
    Ok(())
}

#[derive(Serialize, Deserialize, Debug)]
#[serde(deny_unknown_fields)]
pub struct Envelope {
    pub signed: String,
    pub signature: String,
}

#[derive(Serialize, Deserialize, Debug, Clone)]
#[serde(deny_unknown_fields)]
pub struct Manifest {
    pub schema: u8,
    pub source: String,
    pub version: String,
    pub build: u64,
    pub artifacts: Vec<Artifact>,
}

#[derive(Serialize, Deserialize, Debug, Clone)]
#[serde(deny_unknown_fields)]
pub struct Artifact {
    pub target: String,
    pub size: u64,
    pub sha256: String,
    pub client_sha256: String,
    pub launcher_sha256: String,
}

impl Artifact {
    pub fn archive_path(&self) -> String {
        format!("sha256/{}/jarvis-{}.tar.gz", self.sha256, self.target)
    }
}

pub fn launcher_name(target: &str) -> String {
    let ext = if target.ends_with("-msvc") {
        ".exe"
    } else {
        ""
    };
    format!("jarvis-launcher-{target}{ext}")
}

pub fn launcher_path(target: &str, digest: &str) -> String {
    format!("sha256/{digest}/{}", launcher_name(target))
}

pub fn client_name(target: &str) -> &'static str {
    if target.ends_with("-msvc") {
        "jarvis-rs.exe"
    } else {
        "jarvis-rs"
    }
}

pub(crate) type Revision = ([u32; 3], u64);

impl Manifest {
    pub(crate) fn revision(&self) -> Result<Revision> {
        let mut parts = self.version.split('.');
        let mut version = [0; 3];
        for number in &mut version {
            let Some(part) = parts.next() else {
                bail!("invalid release version")
            };
            ensure!(
                part.len() <= 9
                    && part.bytes().all(|b| b.is_ascii_digit())
                    && (part == "0" || !part.starts_with('0')),
                "invalid release version"
            );
            *number = part.parse()?;
        }
        ensure!(
            parts.next().is_none() && self.build < 10_000_000_000,
            "invalid release revision"
        );
        Ok((version, self.build))
    }

    pub fn validate(&self) -> Result<()> {
        check_source(&self.source)?;
        self.revision()?;
        ensure!(
            self.schema == 1 && (1..=TARGETS.len()).contains(&self.artifacts.len()),
            "invalid manifest"
        );
        for (i, a) in self.artifacts.iter().enumerate() {
            ensure!(
                TARGETS.contains(&a.target.as_str())
                    && !self.artifacts[..i]
                        .iter()
                        .any(|other| other.target == a.target)
                    && (1..=ARCHIVE_LIMIT).contains(&a.size)
                    && [&a.sha256, &a.client_sha256, &a.launcher_sha256]
                        .iter()
                        .all(|v| digest_name(v)),
                "invalid platform artifact"
            );
        }
        Ok(())
    }

    pub fn artifact(&self, target: &str) -> Result<&Artifact> {
        self.artifacts
            .iter()
            .find(|a| a.target == target)
            .ok_or_else(|| anyhow::anyhow!("no Jarvis release for {target}"))
    }

    pub fn verify(bytes: &[u8], key: &[u8], source: &str) -> Result<Self> {
        ensure!(
            bytes.len() as u64 <= MANIFEST_LIMIT,
            "manifest exceeds size limit"
        );
        let envelope: Envelope = serde_json::from_slice(bytes)?;
        signature::UnparsedPublicKey::new(&signature::ED25519, key)
            .verify(
                envelope.signed.as_bytes(),
                &hex::decode(envelope.signature)?,
            )
            .map_err(|_| anyhow::anyhow!("invalid release signature"))?;
        let manifest: Self = serde_json::from_str(&envelope.signed)?;
        manifest.validate()?;
        ensure!(manifest.source == source, "wrong distribution source");
        Ok(manifest)
    }
}

/// Read the small, fixed archive format into a fresh private directory. Never
/// join a name supplied by tar to the filesystem or honor its permissions.
pub fn unpack(reader: impl Read, target: &str, dir: &std::path::Path) -> Result<String> {
    use std::fs::File;
    let program = client_name(target);
    let mut tar = tar::Archive::new(flate2::bufread::GzDecoder::new(io::BufReader::new(reader)));
    let files = [
        (format!("bin/{program}"), program, CLIENT_LIMIT),
        ("LICENSE".into(), "LICENSE", DOC_LIMIT),
        ("README.md".into(), "README.md", DOC_LIMIT),
    ];
    {
        let mut entries = tar.entries()?.raw(true);
        for (expected, name, limit) in files {
            let mut entry = entries
                .next()
                .ok_or_else(|| anyhow::anyhow!("incomplete client archive"))??;
            ensure!(
                entry.header().entry_type().is_file()
                    && entry.path_bytes().as_ref() == expected.as_bytes()
                    && (1..=limit).contains(&entry.size()),
                "unexpected archive member"
            );
            let mut file = File::create_new(dir.join(name))?;
            ensure!(
                io::copy(&mut entry, &mut file)? == entry.size(),
                "truncated archive member"
            );
            file.sync_all()?;
        }
        ensure!(entries.next().is_none(), "unexpected extra archive member");
    }
    // tar stops at the first zero record. Require the second record and
    // finish gzip, including its integrity check, without expanding junk.
    let mut decoder = tar.into_inner();
    let mut tail = Vec::new();
    decoder.by_ref().take(513).read_to_end(&mut tail)?;
    ensure!(
        tail == [0; 512] && decoder.into_inner().read(&mut [0])? == 0,
        "invalid end of archive"
    );
    let path = dir.join(program);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o700))?;
    }
    Ok(hash_reader(File::open(path)?)?)
}
