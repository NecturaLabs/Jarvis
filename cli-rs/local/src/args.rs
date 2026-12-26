use crate::{Error, LIMIT, Result, SCAN, instructions, valid_digest};
use serde_json::Value;

pub const TOOLS: [&str; 9] = [
    "list_files",
    "search_files",
    "read_file",
    "write_file",
    "run_command",
    "command_output",
    "stop_command",
    "read_guide",
    "calculate",
];

pub fn validate(name: &str, args: &Value, editor: bool) -> Result<()> {
    let invalid = || Error::invalid("Check the tool's required fields, types and limits.");
    let object = args.as_object().ok_or_else(invalid)?;
    let (allowed, required): (&[&str], &[&str]) = match name {
        "list_files" => (&["path", "offset", "revision", "pattern", "changed"], &[]),
        "read_file" => (
            &[
                "path",
                "offset",
                "revision",
                "from_line",
                "from_char",
                "lines",
            ],
            &["path"],
        ),
        "search_files" => (
            &[
                "path",
                "offset",
                "revision",
                "query",
                "glob",
                "mode",
                "regex",
                "match_case",
                "context",
            ],
            &[],
        ),
        "write_file" => (
            &["path", "content", "mode", "reason", "find", "append"],
            &["path", "content"],
        ),
        "run_command" => (
            &[
                "mode",
                "command",
                "background",
                "timeout_s",
                "watch",
                "port",
            ],
            &["command"],
        ),
        "command_output" => (&["id", "wait_s"], &["id"]),
        "stop_command" => (&["id"], &["id"]),
        "read_guide" => (&["id", "target", "offset"], &["id"]),
        "calculate" => (&["expression"], &["expression"]),
        _ => return Err(Error::denied("Unknown local tool.")),
    };
    if required.iter().any(|k| !object.contains_key(*k)) {
        return Err(invalid());
    }
    for (key, value) in object {
        if !allowed.contains(&key.as_str()) {
            return Err(invalid());
        }
        let length = |min, max| {
            value
                .as_str()
                .is_some_and(|s| (min..=max).contains(&s.chars().count()))
        };
        let number = |min, max| value.as_u64().is_some_and(|v| (min..=max).contains(&v));
        let valid = match key.as_str() {
            "path" => length(
                usize::from(name != "list_files"),
                if editor { 200 } else { 4096 },
            ),
            "content" => length(0, LIMIT),
            "find" => length(1, LIMIT),
            "reason" | "expression" => length(1, 300),
            "query" => length(1, 300),
            "glob" | "pattern" => length(1, 100),
            "command" => length(1, 4000),
            "append" | "changed" | "regex" | "match_case" | "background" => value.is_boolean(),
            "timeout_s" => number(1, 600),
            "wait_s" => number(0, 60),
            "port" => number(1024, 65535),
            "watch" => length(1, 300),
            "context" => number(0, 3),
            "offset" => number(
                0,
                if name == "read_guide" {
                    4096
                } else {
                    SCAN as u64
                },
            ),
            "lines" | "from_line" => number(1, LIMIT as u64),
            "from_char" => number(1, SCAN as u64),
            "revision" => value.as_str().is_some_and(valid_digest),
            "mode" if name == "write_file" => matches!(
                value.as_str(),
                Some("create" | "append" | "edit" | "write" | "restore")
            ),
            "mode" if name == "search_files" => {
                matches!(value.as_str(), Some("content" | "files" | "count"))
            }
            "mode" => matches!(value.as_str(), Some("check" | "shell")),
            "id" if name != "read_guide" => length(1, 20),
            "id" => value.as_str().and_then(instructions::guide).is_some(),
            "target" => matches!(
                value.as_str(),
                Some("web" | "react" | "apple" | "react_apple")
            ),
            _ => false,
        };
        if !valid {
            return Err(invalid());
        }
    }
    Ok(())
}
