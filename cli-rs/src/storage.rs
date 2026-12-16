//! Client data. Keep erase, export and uninstall scopes independent.
use crate::{
    Profile, Reply,
    profile::{atomic, private_dir},
};
use anyhow::{Context, Result, bail, ensure};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::BTreeSet,
    fs::{self, File, OpenOptions},
    io::{self, IsTerminal, Write},
    path::{Path, PathBuf},
};

pub fn redacted(text: &str) -> String {
    static MASK: std::sync::LazyLock<Regex> = std::sync::LazyLock::new(|| {
        Regex::new(r"(?is)-----BEGIN[A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END[A-Z0-9 ]*PRIVATE KEY-----|$)|\b(?:\w*token|api[_-]?key|password|secret)=[^/\\\s]+|\bbearer +[A-Za-z0-9._~+/-]{16,}=*|(?:gh[pousr]_|github_pat_|sk-|xox[abprs]-)[a-z0-9_-]{10,}|A[KS]IA[0-9A-Z]{16}|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}|://[^\s:/@]+:[^\s/@]+@").unwrap()
    });
    MASK.replace_all(text, "[redacted]")
        .chars()
        .filter(|&c| !c.is_control() || matches!(c, '\n' | '\t'))
        .collect()
}
pub fn read_json(path: &Path) -> Result<Value> {
    let meta = path.symlink_metadata()?;
    ensure!(
        meta.is_file() && meta.len() <= 32 * 1024 * 1024,
        "Invalid state file"
    );
    Ok(serde_json::from_slice(&fs::read(path)?)?)
}
pub fn canonical(folder: &Path) -> Result<PathBuf> {
    let path = folder.canonicalize()?;
    #[cfg(windows)]
    {
        let s = path.to_string_lossy();
        if let Some(unc) = s.strip_prefix(r"\\?\UNC\") {
            return Ok(PathBuf::from(format!(r"\\{unc}")));
        }
        if let Some(local) = s.strip_prefix(r"\\?\") {
            return Ok(PathBuf::from(local));
        }
    }
    Ok(path)
}
pub fn lock(path: &Path) -> Result<File> {
    private_dir(path.parent().context("Missing lock directory")?)?;
    ensure!(!path.is_symlink(), "Invalid state lock");
    let mut options = OpenOptions::new();
    options.write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        let file = options.create(true).mode(0o600).open(path)?;
        file.try_lock()
            .context("Another client is updating this profile")?;
        Ok(file)
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        Ok(options
            .create_new(true)
            .share_mode(0)
            .custom_flags(0x04000000)
            .open(path)?)
    }
}
pub fn trusted(p: &Profile) -> Result<BTreeSet<String>> {
    let path = p.state.join("trusted-folders.json");
    if !path.try_exists()? {
        return Ok(BTreeSet::new());
    }
    let record = read_json(&path)?;
    Ok(record["folders"]
        .as_array()
        .context("Invalid trusted folder list")?
        .iter()
        .filter_map(Value::as_str)
        .filter(|s| Path::new(s).is_absolute() && !s.contains('\0'))
        .map(str::to_owned)
        .collect())
}
pub fn trust(p: &Profile, remove: Option<&Path>, add: Option<&Path>) -> Result<Reply> {
    let path = p.state.join("trusted-folders.json");
    let _lock = if remove.is_some() || add.is_some() {
        Some(lock(&path.with_extension("lock"))?)
    } else {
        None
    };
    let mut current = trusted(p)?;
    let mut removed = None;
    let mut changed = false;
    if let Some(folder) = remove {
        let key = if folder.exists() {
            canonical(folder)?
        } else {
            std::path::absolute(folder)?
        };
        let target = key.to_string_lossy();
        if current.remove(target.as_ref()) {
            removed = Some(redacted(&target));
            changed = true;
        }
    }
    if let Some(folder) = add {
        changed |= current.insert(
            canonical(folder)?
                .to_str()
                .context("Invalid folder name")?
                .to_owned(),
        );
    }
    if changed {
        atomic(&path, &serde_json::to_vec(&json!({"folders":current}))?)?;
    }
    let folders: Vec<_> = current.iter().map(|s| redacted(s)).collect();
    let text = if let Some(ref name) = removed {
        format!("ok   removed {name}")
    } else if remove.is_some() {
        "FAIL Folder was not in the trusted list".to_string()
    } else if folders.is_empty() {
        "note No trusted folders yet.".to_string()
    } else {
        folders.join("\n")
    };
    Ok(Reply::fields(
        u8::from(remove.is_some() && removed.is_none()),
        text,
        json!({"folders":folders,"removed":removed}),
    ))
}
pub fn archive(p: &Profile, dest: &Path) -> Result<Reply> {
    let out = std::path::absolute(dest)?;
    ensure!(!out.try_exists()?, "Archive already exists");
    let dir = out.parent().context("Archive needs a parent folder")?;
    fs::create_dir_all(dir)?;
    let mut temp = tempfile::NamedTempFile::new_in(dir)?;
    let mut paths: Vec<_> = ["audit.jsonl", "chat-conversation.json", "tui-history"]
        .into_iter()
        .map(|s| p.state.join(s))
        .collect();
    let sessions = p.state.join("sessions");
    if sessions.is_dir() {
        ensure!(
            !sessions.is_symlink(),
            "Refusing a linked sessions directory"
        );
        let mut files = fs::read_dir(sessions)?
            .map(|e| e.map(|e| e.path()))
            .collect::<io::Result<Vec<_>>>()?;
        files.sort();
        paths.extend(
            files
                .into_iter()
                .filter(|f| f.extension().is_some_and(|v| v == "json")),
        );
    }
    let mut included = Vec::new();
    let mut writer = zip::ZipWriter::new(temp.as_file_mut());
    for file in paths {
        if !file.try_exists()? {
            continue;
        }
        ensure!(file.symlink_metadata()?.is_file(), "Unsafe archive source");
        let name = file
            .strip_prefix(&p.state)?
            .to_str()
            .context("Invalid filename")?
            .replace('\\', "/");
        ensure!(
            !name
                .split('/')
                .any(|s| s == ".." || s.contains(':') || s.is_empty()),
            "Invalid archive entry"
        );
        writer.start_file(
            &name,
            zip::write::SimpleFileOptions::default().unix_permissions(0o600),
        )?;
        io::copy(&mut File::open(file)?, &mut writer)?;
        included.push(name);
    }
    writer.finish()?.sync_all()?;
    temp.persist_noclobber(&out)?;
    Ok(Reply::fields(
        0,
        format!(
            "ok   archived {} file(s) to {}",
            included.len(),
            out.display()
        ),
        json!({"path":out,"files":included}),
    ))
}
fn erase(path: &Path, removed: &mut Vec<String>) -> Result<()> {
    if !path.try_exists()? {
        return Ok(());
    }
    let meta = path.symlink_metadata()?;
    ensure!(!meta.is_symlink(), "Refusing to remove a linked state path");
    if meta.is_dir() {
        fs::remove_dir_all(path)?;
    } else {
        fs::remove_file(path)?;
    }
    removed.push(path.display().to_string());
    Ok(())
}
pub fn forget(p: &Profile, everything: bool) -> Result<Reply> {
    if !everything {
        return Ok(Reply::message(
            2,
            "FAIL pass --everything to erase local sessions and history",
        ));
    }
    let _guard = lock(&p.state.join("sessions.lock"))?;
    let mut removed = vec![];
    for name in [
        "audit.jsonl",
        "chat-conversation.json",
        "tui-history",
        "sessions",
    ] {
        erase(&p.state.join(name), &mut removed)?;
    }
    Ok(Reply::fields(
        0,
        format!("ok   cleared {} local item(s)", removed.len()),
        json!({"removed":removed}),
    ))
}
pub fn uninstall(p: &Profile, yes: bool, purge: bool, instruction: &str) -> Result<Reply> {
    if purge && !yes {
        return Ok(Reply::error(
            2,
            "FAIL pass --yes with --purge-state to remove saved sessions",
        ));
    }
    let mut purged = vec![];
    if yes {
        let _guard = lock(&p.state.join("tester-auth.lock"))?;
        let path = p.state.join("tester-auth.json");
        if path.try_exists()? {
            fs::remove_file(path)?;
            purged.push("credentials".into());
        }
    }
    if purge {
        let _guard = lock(&p.state.join("sessions.lock"))?;
        erase(&p.state.join("sessions"), &mut purged)?;
        erase(&p.cache.join("vad"), &mut purged)?;
    }
    Ok(Reply::fields(
        0,
        format!("note Remove the CLI with: {instruction}"),
        json!({"instruction":instruction,"purged":purged}),
    ))
}
pub fn confirm(question: &str) -> bool {
    if !io::stdin().is_terminal() || !io::stderr().is_terminal() {
        return false;
    }
    eprint!("{question} [y/N] ");
    let _ = io::stderr().flush();
    let mut answer = String::new();
    io::stdin().read_line(&mut answer).is_ok()
        && matches!(answer.trim().to_ascii_lowercase().as_str(), "yes" | "y")
}
pub fn audit(p: &Profile, event: &Value) -> Result<()> {
    private_dir(&p.state)?;
    let target = p.state.join("audit.jsonl");
    if target.is_symlink() {
        bail!("Refusing a linked audit file");
    }
    let mut options = OpenOptions::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut stream = options.append(true).create(true).open(target)?;
    let mut record = event.clone();
    record["at"] = json!(chrono::Utc::now().to_rfc3339());
    let mut bytes = serde_json::to_vec(&record)?;
    bytes.push(b'\n');
    stream.write_all(&bytes)?;
    Ok(())
}
