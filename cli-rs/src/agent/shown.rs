//! What the terminal shows for one tool call: a name, its main argument, one result line and a preview.
use super::clean;
use crate::storage;
use serde_json::{Value, json};

/// Unchanged lines kept on each side of an edit.
const CONTEXT: usize = 3;
/// Most rows one call sends to the terminal, folded or not.
const MAX_ROWS: usize = 400;
/// The terminal folds a long command. Ctrl+O shows this much of it.
const MAX_INPUT: usize = 4000;

fn safe(text: &str) -> String {
    storage::redacted(&clean(text))
}

fn count(n: usize, noun: &str, numbers: &str) -> String {
    let shown = jarvis_terminal::figures(&jarvis_terminal::grouped(n as u64), numbers);
    format!("{shown} {noun}{}", if n == 1 { "" } else { "s" })
}

/// What a preview call did, in place of the handles and hashes meant for the model.
fn previewed(name: &str, args: &Value) -> String {
    let text = |key: &str| args[key].as_str().unwrap_or_default();
    match (name, text("action")) {
        ("preview_open", _) => text("path").into(),
        ("preview_inspect", _) => match (text("requirement"), text("metric")) {
            ("", "") => "check".into(),
            ("", metric) => metric.into(),
            (wanted, _) => wanted.into(),
        },
        ("preview_close", _) => "close".into(),
        (_, "key") => format!("press {}", text("key")),
        (_, "type") => format!("type into {}", text("ref")),
        (_, "wheel") => "scroll".into(),
        (_, "viewport") => format!("resize to {} wide", args["width"]),
        (_, action @ ("click" | "focus")) => format!("{action} {}", text("ref")),
        (_, action) => action.into(),
    }
}

/// Errors the page reported, from the observation below the model's note.
fn page_state(detail: &str, numbers: &str) -> String {
    let seen: Value = detail
        .split_once('\n')
        .and_then(|(_, seen)| serde_json::from_str(seen).ok())
        .unwrap_or_default();
    let errors = seen["errors"]
        .as_str()
        .and_then(|list| serde_json::from_str::<Vec<Value>>(list).ok())
        .map(|list| list.len());
    let failed = seen["measurements"]["networkErrors"].as_u64().unwrap_or(0) as usize;
    match errors {
        Some(n) if n + failed > 0 => format!("Page has {}", count(n + failed, "error", numbers)),
        Some(_) => "Page has no errors".into(),
        None => "Done".into(),
    }
}

/// What a command the user typed printed. Success needs no exit code.
pub(super) fn printed(result: &Value) -> String {
    let text = result["text"].as_str().unwrap_or_default();
    let Some(code) = result["exit_code"].as_i64() else {
        return text.into();
    };
    // The first line repeats the exit code.
    let output = text.split_once('\n').map_or("", |(_, rest)| rest);
    match (code, output.trim().is_empty()) {
        (0, true) => "(No output)".into(),
        (0, false) => output.into(),
        (_, true) => format!("Error: Exit code {code}"),
        _ => format!("Error: Exit code {code}\n{output}"),
    }
}

fn title(name: &str) -> String {
    let mut words = name.replace('_', " ");
    if let Some(first) = words.get_mut(..1) {
        first.make_ascii_uppercase();
    }
    words
}

/// Numbered rows of one change: `[line, " " | "+" | "-", text]`, with how many were added and removed.
fn change(old: &str, new: &str) -> (Vec<Value>, usize, usize) {
    let (a, b): (Vec<_>, Vec<_>) = (old.lines().collect(), new.lines().collect());
    let head = a.iter().zip(&b).take_while(|(x, y)| x == y).count();
    let tail = a[head..]
        .iter()
        .rev()
        .zip(b[head..].iter().rev())
        .take_while(|(x, y)| x == y)
        .count();
    let (gone, fresh) = (&a[head..a.len() - tail], &b[head..b.len() - tail]);
    let from = head.saturating_sub(CONTEXT);
    let mut rows = Vec::new();
    let mut put = |start: usize, sign: &str, lines: &[&str]| {
        for (i, line) in lines.iter().enumerate() {
            rows.push(json!([start + i + 1, sign, line]));
        }
    };
    put(from, " ", &a[from..head]);
    put(head, "-", gone);
    put(head, "+", fresh);
    let end = b.len() - tail;
    put(end, " ", &b[end..(end + CONTEXT).min(b.len())]);
    (rows, gone.len(), fresh.len())
}

fn wrote(input: &str, result: &Value, numbers: &str) -> Option<(&'static str, String, Vec<Value>)> {
    let old = result["change"][0].as_str()?;
    let new = safe(result["change"][1].as_str()?);
    if old.is_empty() {
        let rows = new
            .lines()
            .enumerate()
            .map(|(i, line)| json!([i + 1, " ", line]))
            .collect::<Vec<_>>();
        let summary = format!("Wrote {} to {input}", count(rows.len(), "line", numbers));
        return Some(("Write", summary, rows));
    }
    let (rows, gone, fresh) = change(&safe(old), &new);
    let summary = match (fresh, gone) {
        (0, 0) => "No lines changed".into(),
        (n, 0) => format!("Added {}", count(n, "line", numbers)),
        (0, n) => format!("Removed {}", count(n, "line", numbers)),
        (n, m) => format!(
            "Added {}, removed {}",
            count(n, "line", numbers),
            count(m, "line", numbers)
        ),
    };
    Some(("Update", summary, rows))
}

/// Adds the display fields to a tool event. The full result stays in `detail`.
pub(super) fn describe(event: &mut Value, name: &str, args: &Value, result: &Value, numbers: &str) {
    let ok = event["outcome"] == "ok";
    let detail = event["detail"].as_str().unwrap_or_default().to_owned();
    let lines = detail.lines().filter(|s| !s.trim().is_empty()).count();
    let key = match name {
        "run_command" => "command",
        "web_read" => "url",
        "search_files" | "web_search" | "reddit_search" | "spotify_play" | "spotify_queue" => {
            "query"
        }
        "read_guide" => "id",
        "reddit_read" => "post_id",
        "calculate" => "expression",
        "remember" => "note",
        "create_document" => "output",
        _ => "path",
    };
    let preview = name.starts_with("preview_");
    let mut input = if preview {
        safe(&previewed(name, args))
    } else {
        safe(args[key].as_str().unwrap_or_default())
    };
    input = input.trim().to_owned();
    if input.chars().count() > MAX_INPUT {
        input = input.chars().take(MAX_INPUT).chain(['…']).collect();
    }
    let mut label = match name {
        "run_command" if cfg!(windows) => "Shell".into(),
        "run_command" => "Bash".into(),
        "read_file" => "Read".into(),
        "write_file" => "Write".into(),
        "list_files" => "List".into(),
        "search_files" => "Search".into(),
        "web_read" => "Fetch".into(),
        "read_guide" => "Guide".into(),
        "remember" if args["action"] == "forget" => "Forget".into(),
        "other" => "Unknown action".into(),
        _ if preview => "Preview".into(),
        _ => title(name),
    };
    let mut rows = Vec::new();
    let mut fold = 0;
    let summary = if name == "run_command" && result["exit_code"].is_i64() {
        // The first line repeats the exit code.
        let output = detail.strip_prefix("exit ").map_or(detail.as_str(), |s| {
            s.split_once('\n').map_or("", |(_, s)| s)
        });
        rows = output.lines().map(|s| json!([null, " ", s])).collect();
        fold = 3;
        if !ok {
            format!("Error: Exit code {}", result["exit_code"])
        } else if rows.is_empty() {
            "(No output)".into()
        } else {
            String::new()
        }
    } else if !ok {
        let mut words = detail.lines();
        let first = words.next().unwrap_or_default().to_owned();
        rows = words.map(|s| json!([null, " ", s])).collect();
        fold = 3;
        if event["outcome"] == "failed" {
            format!("Error: {first}")
        } else {
            first
        }
    } else if name == "write_file"
        && let Some((verb, text, change)) = wrote(&input, result, numbers)
    {
        label = verb.into();
        rows = change;
        fold = 10;
        text
    } else {
        match name {
            "read_file" => format!("Read {}", count(lines, "line", numbers)),
            "list_files" => format!("Listed {}", count(lines, "path", numbers)),
            "search_files" => format!("Found {}", count(lines, "line", numbers)),
            "web_read" | "reddit_read" => format!("Received {}", count(lines, "line", numbers)),
            "web_search" | "reddit_search" => {
                let found = detail
                    .lines()
                    .filter(|s| {
                        s.split_once(". ").is_some_and(|(n, _)| {
                            !n.is_empty() && n.bytes().all(|c| c.is_ascii_digit())
                        })
                    })
                    .count();
                format!("Found {}", count(found, "result", numbers))
            }
            "read_guide" => "Loaded guide".into(),
            "preview_close" => "Closed".into(),
            _ if preview => page_state(&detail, numbers),
            _ => detail.lines().next().unwrap_or("Done").to_owned(),
        }
    };
    rows.truncate(MAX_ROWS);
    event["label"] = json!(label);
    event["input"] = json!(input);
    event["summary"] = json!(summary);
    event["rows"] = json!(rows);
    event["fold"] = json!(fold);
}

#[cfg(test)]
mod tests {
    use super::*;

    fn shown(name: &str, outcome: &str, args: Value, result: Value) -> Value {
        let mut event = json!({"outcome":outcome,"detail":safe(result["text"].as_str().unwrap())});
        describe(&mut event, name, &args, &result, "comma");
        event
    }

    #[test]
    fn commands_show_their_line_and_output_without_the_exit_line() {
        let event = shown(
            "run_command",
            "ok",
            json!({"command":"bun test"}),
            json!({"text":"exit 0\none\ntwo","exit_code":0}),
        );
        assert_eq!(event["input"], "bun test");
        assert_eq!(event["summary"], "");
        assert_eq!(
            event["rows"],
            json!([[null, " ", "one"], [null, " ", "two"]])
        );
        let event = shown(
            "run_command",
            "failed",
            json!({"command":"deploy password=synthetic-value"}),
            json!({"text":"exit 2\nbad flag","exit_code":2}),
        );
        assert_eq!(event["summary"], "Error: Exit code 2");
        assert!(!event.to_string().contains("synthetic-value"), "{event}");
        let event = shown(
            "run_command",
            "ok",
            json!({"command":"true"}),
            json!({"text":"exit 0","exit_code":0}),
        );
        assert_eq!(event["summary"], "(No output)");
    }

    #[test]
    fn a_preview_says_what_was_done_and_how_the_page_is() {
        let page = "Local handle 0123456789abcdef. Build abc.\n{\"errors\":\"[]\",\"measurements\":{\"networkErrors\":0}}";
        let event = shown(
            "preview_interact",
            "ok",
            json!({"handle":"0123456789abcdef","action":"key","key":"ArrowLeft"}),
            json!({"text":page}),
        );
        assert_eq!(event["label"], "Preview");
        assert_eq!(event["input"], "press ArrowLeft");
        assert_eq!(event["summary"], "Page has no errors");
        let event = shown(
            "preview_open",
            "ok",
            json!({"path":"dist"}),
            json!({"text":page.replace("Errors\":0", "Errors\":2")}),
        );
        assert_eq!(event["input"], "dist");
        assert_eq!(event["summary"], "Page has 2 errors");
        let event = shown(
            "preview_inspect",
            "ok",
            json!({"handle":"0123456789abcdef"}),
            json!({"text":page}),
        );
        assert_eq!(event["input"], "check");
    }

    #[test]
    fn writes_show_numbered_lines_and_edits_show_a_diff() {
        let event = shown(
            "write_file",
            "ok",
            json!({"path":"a.ts"}),
            json!({"text":"Wrote","change":["","one\ntwo\n"]}),
        );
        assert_eq!(event["label"], "Write");
        assert_eq!(event["summary"], "Wrote 2 lines to a.ts");
        let event = shown(
            "write_file",
            "ok",
            json!({"path":"a.ts"}),
            json!({"text":"Wrote","change":["1\n2\n3\n4\n5\n6\n","1\n2\n3\n4\nfive\nand\n6\n"]}),
        );
        assert_eq!(event["label"], "Update");
        assert_eq!(event["summary"], "Added 2 lines, removed 1 line");
        assert_eq!(
            event["rows"],
            json!([
                [2, " ", "2"],
                [3, " ", "3"],
                [4, " ", "4"],
                [5, "-", "5"],
                [5, "+", "five"],
                [6, "+", "and"],
                [7, " ", "6"]
            ])
        );
    }

    #[test]
    fn look_ups_are_counted_and_failures_say_why() {
        let text = "Results for 'x':\n1. One\n   https://example.com\n2. Two";
        let event = shown(
            "web_search",
            "ok",
            json!({"query":"x"}),
            json!({"text":text}),
        );
        assert_eq!(event["label"], "Web search");
        assert_eq!(event["summary"], "Found 2 results");
        let event = shown(
            "write_file",
            "failed",
            json!({"path":"a"}),
            json!({"text":"File exists."}),
        );
        assert_eq!(event["summary"], "Error: File exists.");
    }
}
