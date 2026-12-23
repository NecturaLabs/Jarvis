use crate::{install::Install, update};
use anyhow::{Context, Result, bail, ensure};
use jarvis_contracts::folders::{FORGET_FIRST, Folders, NO_PURGE};
use serde_json::json;
use std::{env, ffi::OsString, path::Path, process::Command};

fn run(site: &Install, args: &[OsString]) -> Result<i32> {
    let (program, _lease) = site.pin()?;
    // The console delivers Ctrl-C to both processes. Let the client decide
    // whether to cancel a turn or exit, keeping its lease until it finishes.
    ctrlc::set_handler(|| {})?;
    let status = Command::new(program).args(args).status()?;
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(signal) = status.signal() {
            return Ok(128 + signal);
        }
    }
    Ok(status.code().unwrap_or(1))
}

fn bootstrap(site: &Install, args: &[OsString]) -> Result<i32> {
    let mut offline = None;
    let mut modify_path = true;
    let mut migrate = false;
    let mut login = false;
    let mut args = args.iter();
    while let Some(arg) = args.next() {
        match arg.to_str() {
            Some("--offline") => {
                offline = Some(Path::new(args.next().context("missing offline folder")?))
            }
            Some("--migrate") => migrate = true,
            Some("--no-modify-path") => modify_path = false,
            Some("--login") => login = true,
            _ => bail!("unknown Jarvis installer option"),
        }
    }
    site.install(&env::current_exe()?, offline)?;
    println!("Installed Jarvis at {}", site.launcher().display());
    if migrate {
        site.migrate()?;
    }
    if modify_path {
        site.add_path().context(
            "installation succeeded but PATH setup failed, add the executable directory manually",
        )?;
        println!("Open a new terminal to use jarvis-rs.");
    }
    if login {
        return run(site, &["login".into(), "--if-needed".into()]);
    }
    println!("Existing settings and login were kept. To sign in, run jarvis-rs login --if-needed.");
    Ok(0)
}

fn manage(site: &Install, action: &str, args: &[OsString]) -> Result<(String, serde_json::Value)> {
    let usage = "usage: jarvis-rs update [--offline DIR] | rollback | migrate | uninstall [--yes]";
    match (action, args) {
        ("update", _) => {
            let offline = match args {
                [] => None,
                [flag, path] if flag == "--offline" => Some(Path::new(path)),
                _ => bail!(usage),
            };
            let result = update(site, &site.current()?, offline)?;
            Ok((
                result.message,
                json!({"updated":result.updated, "build":result.build}),
            ))
        }
        ("rollback", []) => Ok((site.rollback()?, json!({}))),
        ("migrate", []) => {
            site.migrate()?;
            site.add_path()?;
            let message = "Added the native jarvis alias. Open a new terminal and check which jarvis is first on PATH. The Python installation was kept.";
            Ok((message.into(), json!({})))
        }
        ("uninstall", []) => {
            let hint = "Run jarvis-rs uninstall --yes to remove the native installation and keep your profile and login.";
            Ok((
                format!("{hint}\n{FORGET_FIRST}"),
                json!({"instruction":"jarvis-rs uninstall --yes"}),
            ))
        }
        ("uninstall", [yes]) if yes == "--yes" => {
            site.uninstall()?;
            let mut message = "Removed native Jarvis. The Python installation was kept.".to_owned();
            let mut kept = json!([]);
            if let Some(own) = Folders::here() {
                message = format!("{message}\n{}", own.kept());
                kept = json!([own.state, own.config, own.cache]);
            }
            Ok((message, json!({"instruction":"","kept":kept})))
        }
        _ => bail!(usage),
    }
}

/// Entry point of the stable native launcher. Lifecycle commands also work
/// when the selected CLI cannot start.
pub fn launch() -> Result<i32> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    if args.first().is_some_and(|v| v == "--install") {
        return bootstrap(&Install::configured()?, &args[1..]);
    }
    let filtered: Vec<_> = args.iter().filter(|v| *v != "--agent").cloned().collect();
    let agent = filtered.len() != args.len()
        || env::var("JARVIS_AGENT_FORMAT").is_ok_and(|v| {
            const ON: [&str; 4] = jarvis_contracts::CHOICES.at("agent_format_on").list();
            ON.contains(&v.trim().to_ascii_lowercase().as_str())
        });
    let mut command = filtered.as_slice();
    // A lifecycle command with client flags must not fall through to the client.
    while let Some(flag) = command.first().and_then(|v| v.to_str()) {
        match flag {
            "--read-only" | "--yolo" | "--yolofr" | "--no-voice" | "--listen" | "-c"
            | "--continue" => command = &command[1..],
            "--folder" | "--effort" if command.len() > 1 => command = &command[2..],
            _ if flag.starts_with("--folder=") || flag.starts_with("--effort=") => {
                command = &command[1..]
            }
            _ => break,
        }
    }
    let action = command.first().and_then(|v| v.to_str()).unwrap_or_default();
    let help = command.iter().skip(1).any(|s| s == "--help" || s == "-h");
    // Answered here: the selected client may be an older build that still deletes.
    if action == "uninstall" && !help && command.iter().any(|s| s == "--purge-state") {
        if agent {
            let reply = json!({"error":NO_PURGE,"command":action,"ok":false,"exit":2});
            println!("{reply}");
        } else {
            eprintln!("jarvis-rs: {NO_PURGE}");
        }
        return Ok(2);
    }
    let site = Install::configured()?;
    if matches!(action, "update" | "uninstall") && help {
        return run(&site, &args);
    }
    if matches!(action, "update" | "rollback" | "uninstall" | "migrate") {
        let result = if command.len() == filtered.len() {
            manage(&site, action, &command[1..])
        } else {
            Err(anyhow::anyhow!(
                "Run jarvis-rs {action} without client flags."
            ))
        };
        if agent {
            let code = i32::from(result.is_err());
            let mut reply = match result {
                Ok((text, mut fields)) => {
                    fields["output"] = json!(text);
                    fields
                }
                Err(error) => {
                    let mut fields = json!({"error":error.to_string()});
                    if action == "update" {
                        fields["updated"] = json!(false);
                    }
                    fields
                }
            };
            reply["command"] = json!(action);
            reply["ok"] = json!(code == 0);
            reply["exit"] = json!(code);
            println!("{reply}");
            return Ok(code);
        }
        println!("{}", result?.0);
        return Ok(0);
    }
    ensure!(
        site.launcher().is_file(),
        "run the native Jarvis installer first"
    );
    run(&site, &args)
}
