//! Render clap's parsed arguments and diagnostics using the public Python CLI contract.
use crate::{Args, Reply, storage};
use clap::error::{ContextKind, ContextValue, ErrorKind};
use clap::{Arg, ArgAction, CommandFactory, FromArgMatches};
use serde_json::Value;
use std::ffi::{OsStr, OsString};
use std::sync::LazyLock;

// Regenerate with python cli-rs/contracts/export_help.py > cli-rs/contracts/help.json.
pub(crate) static CONTRACT: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../contracts/help.json")).expect("embedded CLI help")
});

pub fn text(command: &str) -> &'static str {
    CONTRACT["help"][command]
        .as_str()
        .expect("missing CLI help")
}

pub fn migration() -> &'static str {
    CONTRACT["migration"].as_str().unwrap()
}

pub fn warning(mode: &str) -> String {
    CONTRACT["yolo_warning"]
        .as_str()
        .unwrap()
        .replace("--yolo", &format!("--{mode}"))
}

pub fn parse(raw: &[OsString]) -> Result<Args, Reply> {
    let mut parser = Args::command()
        .disable_version_flag(true)
        .arg(
            Arg::new("version")
                .long("version")
                .action(ArgAction::Version),
        )
        .override_help(text(""))
        .mut_subcommands(|sub| {
            let help = text(sub.get_name());
            sub.args_override_self(true).override_help(help)
        });
    let mut argv = raw.iter().map(OsString::as_os_str).collect::<Vec<_>>();
    let mut unknown = Vec::new();
    loop {
        let words = std::iter::once(OsStr::new("jarvis")).chain(argv.iter().copied());
        let result = parser
            .try_get_matches_from_mut(words)
            .and_then(|mut matches| Args::from_arg_matches_mut(&mut matches));
        match result {
            Ok(args) if unknown.is_empty() => return Ok(args),
            Ok(_) => break,
            Err(error) if error.exit_code() == 0 => {
                return Err(Reply::message(0, error.to_string()));
            }
            Err(error) if error.kind() == ErrorKind::UnknownArgument => {
                // argparse collects extras until it can tell whether a required argument is absent.
                // Only retry for the diagnostic. No partial command is ever dispatched.
                let Some(ContextValue::String(extra)) = error.get(ContextKind::InvalidArg) else {
                    return Err(diagnostic(&error, raw));
                };
                let Some(index) = argv.iter().position(|word| {
                    word.to_str().is_some_and(|s| {
                        s == extra || s.split_once('=').is_some_and(|(key, _)| key == extra)
                    })
                }) else {
                    return Err(diagnostic(&error, raw));
                };
                unknown.push(argv.remove(index).to_string_lossy());
                if unknown.len() >= 32 {
                    break;
                }
            }
            Err(error) => return Err(diagnostic(&error, raw)),
        }
    }
    Err(usage_error(
        "",
        &format!(
            "unrecognized arguments: {}",
            storage::redacted(&unknown.join(" "))
        ),
    ))
}

// Only used after parsing has failed. Option values may themselves be command names.
fn scope(raw: &[OsString]) -> &str {
    let mut args = raw.iter().filter_map(|word| word.to_str()).peekable();
    while let Some(word) = args.next() {
        match word {
            "--folder" | "--effort" | "--print" | "-p" | "--resume" | "-r" => {
                args.next_if(|value| !value.starts_with('-'));
            }
            _ if !word.starts_with('-') => {
                return if CONTRACT["help"][word].is_string() {
                    word
                } else {
                    ""
                };
            }
            _ => {}
        }
    }
    ""
}

fn quoted(value: &str) -> String {
    let safe = storage::redacted(value);
    if safe.contains('\'') && !safe.contains('"') {
        format!("{safe:?}")
    } else {
        format!(
            "'{}'",
            safe.replace('\\', "\\\\")
                .replace('\'', "\\'")
                .replace('\n', "\\n")
                .replace('\t', "\\t")
        )
    }
}

fn choice<'a>(arg: &str, bad: &str, valid: impl Iterator<Item = &'a str>) -> String {
    let choices = valid.map(quoted).collect::<Vec<_>>().join(", ");
    format!(
        "argument {arg}: invalid choice: {} (choose from {choices})",
        quoted(bad)
    )
}

fn diagnostic(error: &clap::Error, raw: &[OsString]) -> Reply {
    let context = |key| error.get(key).map(ToString::to_string).unwrap_or_default();
    let invalid = context(ContextKind::InvalidArg);
    let arg = invalid.split_whitespace().next().unwrap_or_default();
    let position = raw
        .iter()
        .rposition(|word| {
            word.to_str()
                .is_some_and(|s| s.split('=').next() == Some(arg))
        })
        .unwrap_or(raw.len());
    let mut command = scope(&raw[..position]);
    let explicit_empty = raw
        .get(position)
        .and_then(|s| s.to_str())
        .is_some_and(|s| s.ends_with('='))
        || raw.get(position + 1).is_some_and(|s| s.is_empty());
    let bad = context(ContextKind::InvalidValue);
    let reason = match error.kind() {
        ErrorKind::InvalidSubcommand => {
            command = "";
            choice(
                "command",
                &context(ContextKind::InvalidSubcommand),
                CONTRACT["commands"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .filter_map(Value::as_str),
            )
        }
        ErrorKind::MissingRequiredArgument => {
            let name = invalid.trim_matches(['<', '>']).to_ascii_lowercase();
            format!("the following arguments are required: {name}")
        }
        ErrorKind::InvalidValue | ErrorKind::ValueValidation
            if bad.is_empty() && !explicit_empty && arg.starts_with("--") =>
        {
            format!("argument {arg}: expected one argument")
        }
        ErrorKind::ValueValidation if arg == "--unused" => {
            format!(
                "argument --unused: {} is not a number of days, one or more",
                quoted(&bad)
            )
        }
        ErrorKind::InvalidValue => {
            let field = match (command, arg) {
                ("spotify", "[ACTION]") => "spotify_action",
                ("wake", "[ACTION]") => "wake_action",
                ("memory", "[ACTION]") => "action",
                _ => arg,
            };
            let choices = match error.get(ContextKind::ValidValue) {
                Some(ContextValue::Strings(values)) => values.as_slice(),
                _ => &[],
            };
            choice(field, &bad, choices.iter().map(String::as_str))
        }
        ErrorKind::TooManyValues => {
            format!("argument {arg}: ignored explicit argument {}", quoted(&bad))
        }
        _ => {
            command = "";
            format!("unrecognized arguments: {}", storage::redacted(&invalid))
        }
    };
    usage_error(command, &reason)
}

fn usage_error(command: &str, reason: &str) -> Reply {
    let usage = text(command).split_once("\n\n").unwrap().0;
    let program = format!("jarvis {command}");
    Reply::error(
        2,
        format!("{usage}\n{}: error: {reason}", program.trim_end()),
    )
}
