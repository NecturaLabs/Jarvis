//! Client data. Keep erase, export and uninstall scopes independent.
use crate::{Profile, Reply, profile::private_dir};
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
    if jarvis_local::credential_input(text) {
        return "[redacted]".into();
    }
    MASK.replace_all(text, "[redacted]")
        .chars()
        .filter(|&c| !c.is_control() || matches!(c, '\n' | '\t'))
        .collect()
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
    let parent = path.parent().context("Missing lock directory")?;
    let name = path
        .file_name()
        .and_then(|n| n.to_str())
        .context("Invalid lock filename")?;
    private_dir(parent)?;
    #[cfg(unix)]
    {
        jarvis_local::ProfileDir::open(parent, true)?
            .lock_file(name)
            .context("Another client is updating this profile")
    }
    #[cfg(windows)]
    {
        let _ = name;
        ensure!(!path.is_symlink(), "Invalid state lock");
        use std::os::windows::fs::OpenOptionsExt;
        Ok(OpenOptions::new()
            .write(true)
            .create_new(true)
            .share_mode(0)
            .custom_flags(0x04000000)
            .open(path)?)
    }
}
pub fn trusted(p: &Profile) -> Result<BTreeSet<String>> {
    Ok(jarvis_local::trusted_paths(&p.state)
        .map_err(anyhow::Error::msg)?
        .into_iter()
        .collect())
}
pub fn trust(p: &Profile, remove: Option<&Path>) -> Result<Reply> {
    let removed = if let Some(folder) = remove
        && jarvis_local::untrust(folder, &p.state).map_err(anyhow::Error::msg)?
    {
        let path = canonical(folder).or_else(|_| std::path::absolute(folder))?;
        Some(jarvis_local::display_folder(&path.to_string_lossy()))
    } else {
        None
    };
    let folders: Vec<_> = trusted(p)
        .unwrap_or_default()
        .into_iter()
        .map(|s| jarvis_local::display_folder(&s))
        .collect();
    let text = if let Some(ref name) = removed {
        format!("ok   removed {name}")
    } else if let Some(folder) = remove {
        let path = canonical(folder).or_else(|_| std::path::absolute(folder))?;
        format!(
            "FAIL {} was not in the trusted list",
            jarvis_local::display_folder(&path.to_string_lossy())
        )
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
    let dir = out.parent().context("Archive needs a parent folder")?;
    if dir.is_file() {
        return Ok(Reply::error(
            1,
            format!("FAIL [Errno 17] File exists: '{}'", dir.display()),
        ));
    }
    if out.try_exists()? {
        return Ok(Reply::message(
            1,
            format!(
                "FAIL {} already exists; refusing to overwrite",
                out.display()
            ),
        ));
    }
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
fn erase(path: &Path, directory: bool, removed: &mut Vec<String>) -> Result<()> {
    if !path.try_exists()? {
        return Ok(());
    }
    let meta = path.symlink_metadata()?;
    ensure!(!meta.is_symlink(), "Refusing to remove a linked state path");
    if directory && meta.is_dir() {
        fs::remove_dir_all(path)?;
    } else if !directory && meta.is_file() {
        fs::remove_file(path)?;
    } else {
        return Ok(());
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
        erase(&p.state.join(name), name == "sessions", &mut removed)?;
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
    if purge {
        let _guard = lock(&p.state.join("sessions.lock"))?;
        erase(&p.state.join("sessions"), true, &mut purged)?;
        erase(&p.cache.join("vad"), true, &mut purged)?;
    }
    let mut report: Vec<_> = purged
        .iter()
        .map(|path| format!("ok   removed {}", redacted(path)))
        .collect();
    report.push(format!("note Remove the CLI with: {instruction}"));
    Ok(Reply::fields(
        0,
        report.join("\n"),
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
    record["at"] = json!(
        jiff::Timestamp::now()
            .strftime("%Y-%m-%dT%H:%M:%S%.f%:z")
            .to_string()
    );
    let mut bytes = serde_json::to_vec(&record)?;
    bytes.push(b'\n');
    stream.write_all(&bytes)?;
    Ok(())
}

/// Only offer approval when the user can inspect the whole, unmasked action.
pub fn approval_text(q: &Value) -> Option<String> {
    let mut text = q["text"].as_str()?.to_owned();
    if text.trim().is_empty() {
        return None;
    }
    if q["kind"] == "edit" {
        let new = q["new"].as_str()?;
        for (mark, data) in [("-", q["old"].as_str()), ("+", Some(new))] {
            if let Some(body) = data {
                if body.len() > 131072 {
                    return None;
                }
                for line in body.split('\n') {
                    text.push('\n');
                    text.push_str(mark);
                    text.push(' ');
                    text.push_str(line);
                }
            }
        }
    }
    if text.chars().count() > 32768
        || text
            .chars()
            .any(|c| matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'))
        || redacted(&text) != text
    {
        return None;
    }
    Some(text)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn approving_an_edit_requires_the_complete_review() {
        let mut action =
            json!({"kind":"edit","text":"Edit file","old":"first\nsecond","new":"first\nthird"});
        let prompt = approval_text(&action).unwrap();
        assert!(
            prompt.contains("- second") && prompt.contains("+ third"),
            "{prompt}"
        );
        action["new"] = json!("hidden\u{1b}[2J");
        assert!(approval_text(&action).is_none());
        action["new"] = json!("x".repeat(32769));
        assert!(approval_text(&action).is_none());
    }

    #[test]
    fn redacted_masks_sudo_stdin_without_flagging_downstream_program_flags() {
        assert_eq!(redacted("sudo pacman -Syu"), "sudo pacman -Syu");
        assert_eq!(redacted("echo pw | sudo -S true"), "[redacted]");
        assert_eq!(redacted("sudo -S $SECRET"), "[redacted]");
    }
}
