//! Manual updates for standalone Jarvis Web installations.
use crate::{Update, bundle, files};
use anyhow::{Result, ensure};
use std::{fs, path::Path};

/// Web builds pin the publishing site at compile time. Never use the login
/// gateway, chat content, a command argument or a URL supplied by the manifest.
pub fn web_update() -> Option<Result<Update>> {
    let identity = std::hint::black_box(env!("JARVIS_WEB_ID"));
    let mut parts = identity
        .strip_prefix("JARVIS-WEB:")?
        .strip_suffix(';')?
        .splitn(3, ':');
    let current = parts.next()?.parse().ok()?;
    let target = parts.next()?;
    let site = parts.next().filter(|s| !s.is_empty())?;
    Some(
        std::env::current_exe()
            .map_err(anyhow::Error::from)
            .and_then(|exe| apply(&exe, site, target, current, None)),
    )
}

fn apply(
    exe: &Path,
    site: &str,
    target: &str,
    current: u64,
    offline: Option<&Path>,
) -> Result<Update> {
    use crate::feed::fetch;
    use anyhow::Context;
    bundle::check_source(site)?;
    ensure!(
        bundle::TARGETS.contains(&target),
        "Unsupported Web release platform"
    );
    let dir = exe.parent().context("Missing installation directory")?;
    let receipt = dir.join(".jarvis.sha256");
    let _guard = files::lock(&dir.join(".jarvis-update.lock"), false)?;
    let verify = || -> Result<String> {
        files::check(exe, false)?;
        let hash = bundle::hash_reader(fs::File::open(exe)?)?;
        let pinned = files::read(&receipt, 136)
            .context("Missing Jarvis Web installation receipt. Install from CLI & ACP first.")?;
        ensure!(
            std::str::from_utf8(&pinned)?
                .lines()
                .any(|line| line == hash),
            "The installed executable differs from its receipt. No files changed."
        );
        Ok(hash)
    };
    let installed = verify()?;
    if files::read(&receipt, 136)?
        .split(|&b| b == b'\n')
        .filter(|line| !line.is_empty())
        .count()
        > 1
    {
        files::atomic(&receipt, format!("{installed}\n").as_bytes(), true)?;
    }
    let mut bytes = Vec::new();
    fetch(
        site,
        offline,
        "cli/release.json",
        bundle::MANIFEST_LIMIT,
        &mut bytes,
    )?;
    let release: serde_json::Value = serde_json::from_slice(&bytes)?;
    let build = release["build"]
        .as_u64()
        .context("Missing Web release number")?;
    let digest = release["sha256"][target]
        .as_str()
        .filter(|s| bundle::digest_name(s))
        .context("Missing Web release checksum")?;
    ensure!(
        build >= current,
        "Jarvis Web lists an older build. Your installed version is unchanged."
    );
    if build == current {
        ensure!(
            installed == digest,
            "The release checksum changed without a newer build."
        );
        return Ok(Update {
            updated: false,
            build,
            message: format!("Jarvis b{build} is up to date."),
        });
    }
    ensure!(
        digest != installed,
        "Newer Web build has the same executable."
    );
    let suffix = if target.ends_with("-msvc") {
        ".exe"
    } else {
        ""
    };
    let path = format!("cli/{digest}/jarvis-{target}{suffix}");
    let mut bytes = Vec::new();
    fetch(site, offline, &path, 64 * 1024 * 1024, &mut bytes)?;
    ensure!(
        bundle::sha256(&bytes) == digest,
        "Jarvis download failed SHA-256 verification."
    );
    let identity = format!("JARVIS-WEB:{build}:{target}:{site};");
    ensure!(
        bytes
            .windows(identity.len())
            .any(|window| window == identity.as_bytes()),
        "Jarvis Web release identity mismatch."
    );
    let mut next = tempfile::NamedTempFile::new_in(dir)?;
    std::io::Write::write_all(&mut next, &bytes)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        next.as_file()
            .set_permissions(fs::Permissions::from_mode(0o700))?;
    }
    next.as_file().sync_all()?;
    ensure!(
        verify()? == installed,
        "Installation changed during download."
    );
    // During replacement either image can be the installed one. On the next
    // run the verified file determines which digest survives an interruption.
    files::atomic(
        &receipt,
        format!("{installed}\n{digest}\n").as_bytes(),
        true,
    )?;
    #[cfg(windows)]
    let previous = dir.join(format!(".jarvis-previous-{installed}.exe"));
    #[cfg(windows)]
    {
        ensure!(
            !previous.try_exists()?,
            "Close older Jarvis sessions and rerun the Web installer."
        );
        fs::rename(exe, &previous)?;
    }
    if let Err(err) = next.persist(exe) {
        #[cfg(windows)]
        fs::rename(&previous, exe)?;
        return Err(err.error.into());
    }
    #[cfg(windows)]
    let _ = fs::remove_file(&previous);
    files::atomic(&receipt, format!("{digest}\n").as_bytes(), true)?;
    Ok(Update {
        updated: true,
        build,
        message: format!(
            "Updated Jarvis from b{current} to b{build}. Open a new session to use it."
        ),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn web_updates_verify_both_files_and_never_downgrade() -> Result<()> {
        let root = tempfile::tempdir()?;
        let exe = root.path().join("jarvis");
        let receipt = root.path().join(".jarvis.sha256");
        let target = bundle::TARGETS[0];
        let new = b"new JARVIS-WEB:2:x86_64-unknown-linux-musl:https://example.invalid;";
        let digest = bundle::sha256(new);
        let artifact = root.path().join(format!("cli/{digest}/jarvis-{target}"));
        fs::create_dir_all(artifact.parent().unwrap())?;
        fs::write(
            root.path().join("cli/release.json"),
            serde_json::to_vec(&serde_json::json!({"build":2,"sha256":{(target):digest}}))?,
        )?;
        fs::write(&exe, b"old")?;
        fs::write(&receipt, bundle::sha256(b"old"))?;
        let run = |build| {
            apply(
                &exe,
                "https://example.invalid",
                target,
                build,
                Some(root.path()),
            )
        };
        fs::write(&artifact, b"corrupt")?;
        assert!(run(1).is_err());
        assert_eq!(fs::read(&exe)?, b"old");
        fs::write(&artifact, new)?;
        fs::write(&receipt, bundle::sha256(b"other"))?;
        assert!(run(1).is_err());
        assert_eq!(fs::read(&exe)?, b"old");
        fs::write(&receipt, bundle::sha256(b"old"))?;
        assert!(run(1)?.updated);
        assert_eq!(fs::read(&exe)?, new);
        assert_eq!(fs::read_to_string(&receipt)?.trim(), digest);
        assert!(!run(2)?.updated);
        assert!(run(3).is_err());
        assert!(run(1).is_err());
        // Interruption after replacement but before committing the receipt.
        fs::write(&receipt, format!("{}\n{digest}\n", bundle::sha256(b"old")))?;
        assert!(!run(2)?.updated);
        assert_eq!(fs::read_to_string(&receipt)?.trim(), digest);
        Ok(())
    }
}
