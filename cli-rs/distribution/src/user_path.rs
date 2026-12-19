//! A removable user PATH entry. Never edit a system profile or a uv directory.
use crate::files::atomic;
use anyhow::{Context, Result, ensure};
use std::{env, fs, path::Path};

#[cfg(unix)]
mod unix {
    use super::*;
    use crate::files::read;
    const BLOCK: &str = "\n# Jarvis native CLI\ncase \"$PATH:\" in\n  \"$HOME/.jarvis-rs/bin:\"*) ;;\n  *) export PATH=\"$HOME/.jarvis-rs/bin:$PATH\" ;;\nesac\n# End Jarvis native CLI\n";
    const FISH: &str = "\n# Jarvis native CLI\nfish_add_path --path --move --prepend \"$HOME/.jarvis-rs/bin\"\n# End Jarvis native CLI\n";
    const FISH_PROFILE: &str = ".config/fish/config.fish";

    pub fn add(root: &Path) -> Result<()> {
        let home = root.parent().unwrap();
        let receipt = root.join("path");
        if receipt.try_exists()? {
            return Ok(());
        }
        let shell = env::var_os("SHELL").unwrap_or_default();
        let profile = match Path::new(&shell).file_name().and_then(|s| s.to_str()) {
            Some("zsh") => ".zshrc",
            Some("fish") => FISH_PROFILE,
            Some("bash") if cfg!(target_os = "macos") && home.join(".bash_profile").is_file() => {
                ".bash_profile"
            }
            Some("bash") if !cfg!(target_os = "macos") => ".bashrc",
            _ => ".profile",
        };
        let path = home.join(profile);
        if profile == FISH_PROFILE {
            fs::create_dir_all(path.parent().unwrap())?;
        }
        let mut bytes = if path.try_exists()? {
            read(&path, 2_097_152)?
        } else {
            vec![]
        };
        let block = if profile == FISH_PROFILE { FISH } else { BLOCK };
        if !bytes.windows(block.len()).any(|w| w == block.as_bytes()) {
            bytes.extend_from_slice(block.as_bytes());
            atomic(&path, &bytes, true).context("could not add Jarvis to your shell profile")?;
            atomic(&receipt, profile.as_bytes(), false)?;
        }
        Ok(())
    }

    pub fn remove(root: &Path) -> Result<()> {
        let profile = String::from_utf8(read(&root.join("path"), 64)?)?;
        ensure!(
            matches!(
                profile.as_str(),
                ".profile" | ".bashrc" | ".bash_profile" | ".zshrc" | FISH_PROFILE
            ),
            "unexpected profile receipt"
        );
        let path = root.parent().unwrap().join(&profile);
        if !path.try_exists()? {
            return Ok(());
        }
        let block = if profile == FISH_PROFILE { FISH } else { BLOCK };
        let mut bytes = read(&path, 2_097_152)?;
        if let Some(i) = bytes
            .windows(block.len())
            .position(|w| w == block.as_bytes())
        {
            bytes.drain(i..i + block.len());
            atomic(&path, &bytes, true)?;
        }
        Ok(())
    }

    pub fn remove_launcher(path: &Path) -> Result<()> {
        fs::remove_file(path)?;
        Ok(())
    }
}

#[cfg(unix)]
pub(crate) use unix::*;

#[cfg(windows)]
mod windows {
    use super::*;
    use std::process::{Command, Stdio};
    fn powershell() -> Result<Command> {
        let root = env::var_os("SystemRoot").context("missing SystemRoot")?;
        let mut cmd = Command::new(
            Path::new(&root)
                .join("System32")
                .join("WindowsPowerShell")
                .join("v1.0")
                .join("powershell.exe"),
        );
        cmd.args(["-NoProfile", "-NonInteractive", "-Command"])
            .stdin(Stdio::null());
        Ok(cmd)
    }

    fn edit(root: &Path, action: &str) -> Result<bool> {
        let bin = root.join("bin");
        ensure!(
            !bin.as_os_str().to_string_lossy().contains(';'),
            "invalid user PATH entry"
        );
        let result = powershell()?
            .env("JARVIS_BIN", &bin)
            .env("JARVIS_PATH_ACTION", action)
            .arg(include_str!("path.ps1"))
            .output()?;
        ensure!(result.status.success(), "could not change the user PATH");
        Ok(result.stdout.starts_with(b"changed"))
    }
    pub fn add(root: &Path) -> Result<()> {
        if edit(root, "add")? {
            atomic(&root.join("path"), b"user", true)?;
        }
        Ok(())
    }
    pub fn remove(root: &Path) -> Result<()> {
        edit(root, "remove")?;
        Ok(())
    }
    pub fn remove_launcher(path: &Path) -> Result<()> {
        if fs::remove_file(path).is_ok() {
            return Ok(());
        }
        // A running executable cannot be unlinked on Windows. Vacate its
        // command name now and let a child remove the renamed file on exit.
        let scratch = tempfile::Builder::new()
            .prefix(".remove-")
            .tempdir_in(path.parent().unwrap())?;
        let retired = scratch.path().join("retired.exe");
        fs::rename(path, &retired)?;
        let _folder = scratch.keep();
        powershell()?
            .env("JARVIS_RETIRED", retired)
            .arg(
                r#"$file = $env:JARVIS_RETIRED
for ($i = 0; $i -lt 120; $i++) {
    try {
        Remove-Item -LiteralPath $file -Force -ErrorAction Stop
        Remove-Item -LiteralPath ([IO.Path]::GetDirectoryName($file)) -ErrorAction Stop
        exit 0
    } catch { Start-Sleep -Milliseconds 250 }
}
exit 1"#,
            )
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .spawn()?;
        Ok(())
    }
}

#[cfg(windows)]
pub(crate) use windows::*;
