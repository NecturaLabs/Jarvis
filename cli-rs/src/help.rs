//! Render clap's parsed arguments and diagnostics with the public help text.
use crate::{Args, Reply, storage};
use clap::error::{ContextKind, ContextValue, ErrorKind};
use clap::{Arg, ArgAction, CommandFactory, FromArgMatches};
use serde_json::Value;
use std::ffi::{OsStr, OsString};
use std::sync::LazyLock;

pub(crate) static CONTRACT: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../contracts/help.json")).expect("embedded CLI help")
});

pub fn text(command: &str) -> &'static str {
    CONTRACT["help"][command]
        .as_str()
        .expect("missing CLI help")
}

pub fn human(original: &str) -> String {
    jarvis_terminal::output_width().map_or_else(|| original.into(), |w| wrap_help(original, w))
}

fn wrap_help(original: &str, width: usize) -> String {
    if width == 0 {
        return original.into();
    }
    let mut lines = Vec::new();
    let mut source = original.lines().peekable();
    while let Some(first) = source.next() {
        let mut raw = first.to_owned();
        // Rejoin descriptions wrapped by the reference formatter before
        // choosing a column for this terminal.
        while let Some(next) = source.next_if(|line| line.starts_with("                        ")) {
            if raw.len() < 24 {
                raw.push_str(&" ".repeat(24 - raw.len()));
            } else {
                raw.push(' ');
            }
            raw.push_str(next.trim());
        }
        if raw.len() <= width && (width >= 64 || !raw.starts_with("  ")) {
            lines.push(raw.to_owned());
            continue;
        }
        let text = raw.trim_start();
        let leading = raw.len() - text.len();
        let indent = leading.min(4).min(width / 4);
        // The embedded reference aligns option descriptions at column 24.
        let (label, body) = if leading < 24
            && raw
                .get(..24)
                .is_some_and(|prefix| prefix.ends_with("  ") && !prefix.trim().is_empty())
        {
            (raw[..24].trim(), raw[24..].trim())
        } else {
            ("", text)
        };
        if !label.is_empty() && width >= 40 {
            let stop = if width >= 64 { 24 } else { 18 };
            if label.len() + indent + 2 <= stop {
                lines.push(jarvis_terminal::command_output(
                    &format!("{:stop$}{body}", &raw[..leading + label.len()]),
                    width,
                ));
                continue;
            }
        }
        let mut line = " ".repeat(indent);
        for (chunk, tab) in [
            (label, indent),
            (
                body,
                if label.is_empty() {
                    indent
                } else {
                    4.min(width / 4)
                },
            ),
        ] {
            if chunk.is_empty() {
                continue;
            }
            if !line.trim().is_empty() {
                lines.push(line);
                line = " ".repeat(tab);
            }
            for word in chunk.split_whitespace() {
                if line.len() > tab && line.len() + 1 + word.len() > width {
                    lines.push(line);
                    line = " ".repeat(tab);
                }
                if line.len() > tab {
                    line.push(' ');
                }
                for part in word.split_inclusive(',') {
                    if line.len() > tab && line.len() + part.len() > width {
                        lines.push(line.trim_end().to_owned());
                        line = " ".repeat(tab);
                    }
                    for ch in part.chars() {
                        if line.len() >= width {
                            lines.push(line);
                            line = " ".repeat(tab);
                        }
                        line.push(ch);
                    }
                }
            }
        }
        lines.push(line);
    }
    lines.join("\n")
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
                let mut reply = Reply::message(0, error.to_string());
                if error.kind() == ErrorKind::DisplayHelp {
                    reply.human = human(&reply.human);
                }
                return Err(reply);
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

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeSet;

    #[test]
    fn the_help_lists_every_command_and_no_other() {
        let parsed: BTreeSet<_> = Args::command()
            .get_subcommands()
            .flat_map(|command| command.get_name_and_visible_aliases())
            .map(str::to_owned)
            .collect();
        let listed: BTreeSet<_> = CONTRACT["commands"]
            .as_array()
            .unwrap()
            .iter()
            .map(|name| name.as_str().unwrap().to_owned())
            .collect();
        assert_eq!(parsed, listed);
        assert!(Args::command().get_subcommands().all(|c| !c.is_hide_set()));
    }

    #[test]
    fn narrow_terminal_preserves_all_help_words() {
        for help in CONTRACT["help"].as_object().unwrap().values() {
            let original = help.as_str().unwrap();
            let narrow = wrap_help(original, 42);
            assert!(narrow.lines().all(|line| line.chars().count() <= 42));
            let content = |s: &str| s.split_whitespace().collect::<String>();
            assert_eq!(content(&narrow), content(original));
            let standard = wrap_help(original, 80);
            assert!(standard.lines().all(|l| l.len() <= 80));
            assert_eq!(content(&standard), content(original));
        }
    }
}

#[cfg(test)]
mod output_tests {
    use super::*;
    #[test]
    fn command_help_fits_standard_terminals() {
        for w in [40, 60, 80, 100, 120] {
            let help = wrap_help(text(""), w);
            assert!(help.lines().all(|line| line.chars().count() <= w), "{w}");
            assert!(
                help.lines()
                    .any(|line| line.trim_start().starts_with("login") && line.contains("Sign in")),
                "{w}"
            );
        }
    }
}

#[cfg(test)]
#[test]
fn help_reflows_reference_continuations_in_the_same_column() {
    let output = wrap_help(text(""), 48);
    let start = output
        .lines()
        .find(|s| s.trim_start().starts_with("usage "))
        .unwrap()
        .find("Show")
        .unwrap();
    let end = output.lines().find(|s| s.contains("reset times.")).unwrap();
    assert_eq!(end.len() - end.trim_start().len(), start);
}
