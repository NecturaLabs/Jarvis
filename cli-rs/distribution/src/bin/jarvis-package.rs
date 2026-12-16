//! Offline build tool. Never shipped with the launcher or the user CLI.
use anyhow::{Context, Result, bail, ensure};
use flate2::{Compression, write::GzEncoder};
use jarvis_distribution::bundle::{
    ARCHIVE_LIMIT, Artifact, CLIENT_LIMIT, DOC_LIMIT, Envelope, Manifest, TARGETS, client_name,
    hash_reader, launcher_name, launcher_path, unpack,
};
use ring::signature::{Ed25519KeyPair, KeyPair};
use std::{
    env,
    fs::{self, File},
    io::{self, Read, Write},
    path::Path,
};

fn archive(
    target: &str,
    client: &str,
    launcher: &str,
    license: &str,
    readme: &str,
    out: &Path,
) -> Result<()> {
    ensure!(TARGETS.contains(&target), "unsupported release target");
    fs::create_dir_all(out)?;
    let mut temp = tempfile::NamedTempFile::new_in(out)?;
    let mut builder = tar::Builder::new(GzEncoder::new(&mut temp, Compression::default()));
    for (input, name, mode, limit) in [
        (
            client,
            format!("bin/{}", client_name(target)),
            0o755,
            CLIENT_LIMIT,
        ),
        (license, "LICENSE".into(), 0o644, DOC_LIMIT),
        (readme, "README.md".into(), 0o644, DOC_LIMIT),
    ] {
        let file = File::open(input)?;
        let size = file.metadata()?.len();
        ensure!((1..=limit).contains(&size), "invalid size for {name}");
        let mut h = tar::Header::new_ustar();
        h.set_size(size);
        h.set_mode(mode);
        h.set_mtime(0);
        h.set_cksum();
        builder.append_data(&mut h, name, file)?;
    }
    builder.into_inner()?.finish()?;
    ensure!(
        temp.as_file().metadata()?.len() <= ARCHIVE_LIMIT,
        "archive too large"
    );
    temp.persist_noclobber(out.join(format!("jarvis-{target}.tar.gz")))?;
    copy(Path::new(launcher), &out.join(launcher_name(target)))?;
    Ok(())
}

fn copy(src: &Path, dest: &Path) -> Result<()> {
    fs::create_dir_all(dest.parent().unwrap())?;
    io::copy(&mut File::open(src)?, &mut File::create_new(dest)?)?;
    Ok(())
}

fn prepare(target: &str, input: &Path, output: &Path) -> Result<Artifact> {
    ensure!(TARGETS.contains(&target), "unsupported release target");
    let archive = input.join(format!("jarvis-{target}.tar.gz"));
    let launcher = input.join(launcher_name(target));
    let size = archive.metadata()?.len();
    ensure!(
        (1..=ARCHIVE_LIMIT).contains(&size)
            && (1..=CLIENT_LIMIT).contains(&launcher.metadata()?.len()),
        "invalid release files"
    );
    let scratch = tempfile::tempdir()?;
    let artifact = Artifact {
        target: target.into(),
        size,
        sha256: hash_reader(File::open(&archive)?)?,
        client_sha256: unpack(File::open(&archive)?, target, scratch.path())?,
        launcher_sha256: hash_reader(File::open(&launcher)?)?,
    };
    copy(&archive, &output.join(artifact.archive_path()))?;
    copy(
        &launcher,
        &output.join(launcher_path(target, &artifact.launcher_sha256)),
    )?;
    Ok(artifact)
}

fn key_from_stdin() -> Result<Ed25519KeyPair> {
    let mut bytes = vec![];
    io::stdin().take(1024).read_to_end(&mut bytes)?;
    Ed25519KeyPair::from_pkcs8_maybe_unchecked(&bytes)
        .map_err(|_| anyhow::anyhow!("expected an Ed25519 PKCS#8 DER signing key on stdin"))
}

fn sign(
    version: &str,
    build: u64,
    source: &str,
    input: &Path,
    out: &Path,
    targets: &[String],
) -> Result<()> {
    let key = key_from_stdin()?;
    fs::create_dir(out).context("use a new directory for each signed distribution")?;
    let mut release = Manifest {
        schema: 1,
        version: version.into(),
        build,
        source: source.into(),
        artifacts: vec![],
    };
    for target in TARGETS {
        if targets.is_empty() || targets.iter().any(|t| t == target) {
            release.artifacts.push(prepare(target, input, out)?);
        }
    }
    ensure!(
        targets.is_empty() || targets.len() == release.artifacts.len(),
        "unknown or duplicate target"
    );
    release.validate()?;
    let signed = serde_json::to_string(&release)?;
    let signature = hex::encode(key.sign(signed.as_bytes()).as_ref());
    let bytes = serde_json::to_vec(&Envelope { signed, signature })?;
    Manifest::verify(&bytes, key.public_key().as_ref(), source)?;
    for (name, template) in [
        ("install.sh", include_str!("../../install.sh")),
        ("install.ps1", include_str!("../../install.ps1")),
    ] {
        let mut script = template.replace("@SOURCE@", source);
        for target in TARGETS {
            let hash = release
                .artifact(target)
                .map_or("", |a| a.launcher_sha256.as_str());
            script = script.replace(&format!("@{target}@"), hash);
        }
        fs::write(out.join(name), script)?;
    }
    fs::write(out.join("latest.json"), bytes)?;
    Ok(())
}

fn main() -> Result<()> {
    let args = env::args().skip(1).collect::<Vec<_>>();
    match args
        .iter()
        .map(String::as_str)
        .collect::<Vec<_>>()
        .as_slice()
    {
        ["archive", target, client, launcher, license, readme, out] => {
            archive(target, client, launcher, license, readme, Path::new(out))
        }
        ["sign", version, build, source, input, out, ..] => sign(
            version,
            build.parse()?,
            source,
            Path::new(input),
            Path::new(out),
            &args[6..],
        ),
        ["public-key"] => {
            println!("{}", hex::encode(key_from_stdin()?.public_key().as_ref()));
            Ok(())
        }
        ["fixture-key", path] => {
            let key = Ed25519KeyPair::generate_pkcs8(&ring::rand::SystemRandom::new())
                .map_err(|_| anyhow::anyhow!("could not create test key"))?;
            let mut options = File::options();
            #[cfg(unix)]
            {
                use std::os::unix::fs::OpenOptionsExt;
                options.mode(0o600);
            }
            options
                .write(true)
                .create_new(true)
                .open(path)?
                .write_all(key.as_ref())?;
            Ok(())
        }
        _ => bail!(
            "expected archive TARGET CLIENT LAUNCHER LICENSE README OUT, sign VERSION BUILD SOURCE INPUT OUT [TARGET ...] < key.der, public-key < key.der, or fixture-key FILE"
        ),
    }
}
