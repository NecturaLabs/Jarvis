use std::sync::atomic::{AtomicBool, Ordering};

use jarvis_contracts::{CHOICES, Json, LIMITS};
use reqwest::Url;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use unicode_normalization::UnicodeNormalization;

use crate::{
    Gateway,
    http::{Failure, Result},
    tools::{answer, invalid_args, required},
};

const CATEGORIES: [&str; 5] = CHOICES.at("artifact_category").names();
const KINDS: Json = CHOICES.at("kind_extension");
const CODE: [(&str, &str); 33] = CHOICES.at("code_extension").pairs();
const ARTIFACT: Json = LIMITS.at("artifact");
const MAX_CONTENT: usize = ARTIFACT.at("bytes").whole();
const MAX_NAME: usize = ARTIFACT.at("name_characters").whole();
const MAX_SLUG: usize = ARTIFACT.at("slug_characters").whole();
const MAX_PATH: usize = LIMITS.at("file_path").at("characters").whole();
const MAX_DEPTH: usize = LIMITS.at("file_path").at("depth").whole();

pub(crate) struct Revision {
    hash: String,
    conditional_delete: bool,
    content: [u8; 32],
    escaped: [u8; 32],
    reviewed: AtomicBool,
}

fn valid_path(path: &str) -> bool {
    path.chars().count() <= MAX_PATH
        && path.split('/').count() <= MAX_DEPTH
        && !path.contains('\\')
        && !path
            .chars()
            .any(|c| c.is_control() || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'))
        && path.split('/').all(|s| !matches!(s, "" | "." | ".."))
}

/// A path as the server writes it: accents joined to their letters (NFC).
fn composed(path: &str) -> String {
    path.nfc().collect()
}

fn valid_artifact(path: &str) -> bool {
    let mut parts = path.split('/');
    let (Some("artifacts"), Some(category), Some(file), None) =
        (parts.next(), parts.next(), parts.next(), parts.next())
    else {
        return false;
    };
    CATEGORIES.contains(&category)
        && !file.contains("..")
        && file.len() <= MAX_NAME
        && file
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_alphanumeric)
        && file
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.-".contains(&b))
}

fn extension(kind: &str, language: &str) -> Result<&'static str> {
    Ok(match kind {
        "markdown" => KINDS.at("markdown").list::<2>()[0],
        "html" => KINDS.at("html").list::<2>()[0],
        "code" => {
            let language = language.trim().to_ascii_lowercase();
            CODE.iter()
                .find(|(name, _)| *name == language)
                .map_or("txt", |(_, extension)| extension)
        }
        _ => return Err(invalid_args()),
    })
}

/// Resolve the exact path for an artifact_create approval before dispatch.
pub fn artifact_path(args: &Value) -> std::result::Result<String, String> {
    let title = required(args, "title")?;
    let category = required(args, "category")?;
    if title.chars().count() > 120 || !CATEGORIES.contains(&category) {
        return Err(invalid_args().into());
    }
    let mut slug = String::new();
    for c in title.nfkd().filter(char::is_ascii) {
        if slug.len() == MAX_SLUG {
            break;
        }
        if c.is_ascii_alphanumeric() {
            slug.push(c.to_ascii_lowercase())
        } else if !slug.is_empty() && !slug.ends_with('-') {
            slug.push('-')
        }
    }
    let slug = if slug.is_empty() {
        "untitled"
    } else {
        slug.trim_end_matches('-')
    };
    let ext = extension(
        required(args, "kind")?,
        args["language"].as_str().unwrap_or(""),
    )?;
    Ok(format!("artifacts/{category}/{slug}.{ext}"))
}

fn kind(path: &str) -> &'static str {
    const MARKDOWN: [&str; 2] = KINDS.at("markdown").list();
    const HTML: [&str; 2] = KINDS.at("html").list();
    let (_, end) = path.rsplit_once('.').unwrap_or_default();
    let end = end.to_ascii_lowercase();
    if MARKDOWN.contains(&end.as_str()) {
        "markdown"
    } else if HTML.contains(&end.as_str()) {
        "html"
    } else {
        "code"
    }
}

// Reserve the space the agent needs to escape the untrusted file text.
fn prefix(text: &str, mut budget: usize) -> &str {
    for (i, c) in text.char_indices() {
        let cost = if c == '<' || c == '>' { 4 } else { 1 };
        if cost > budget {
            return &text[..i];
        }
        budget -= cost;
    }
    text
}

impl Gateway {
    fn fetch_file(&self, endpoint: &str, path: &str, cancel: &AtomicBool) -> Result<Value> {
        let mut route = format!("/gateway/v1/workspace/{endpoint}");
        if !path.is_empty() {
            let mut base = Url::parse(self.server()).map_err(|_| invalid_args())?;
            base.query_pairs_mut().append_pair("path", path);
            route.push('?');
            route.push_str(base.query().ok_or_else(invalid_args)?);
        }
        self.session.json("GET", &route, &Value::Null, cancel)
    }

    fn read(&mut self, path: &str, cancel: &AtomicBool) -> Result<Value> {
        self.observed.remove(&composed(path));
        let data = self.fetch_file("file", path, cancel)?;
        if data["binary"] == true {
            return Err(Failure::new(
                "binary",
                format!(
                    "{path} is a binary file ({} B).",
                    data["size"].as_u64().unwrap_or(0)
                ),
            )
            .sent());
        }
        let content = data["content"].as_str().ok_or_else(Failure::invalid)?;
        let shown = prefix(content, self.text_budget.saturating_sub(200));
        let revision = data["revision"].as_str().filter(|s| {
            data["path"] == path
                && s.len() == 64
                && s.bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        });
        // The host reports the original file size even after decoding a BOM or UTF-16.
        // Check the preview's completeness here and UTF-8 byte counts on write receipts.
        let partial = shown != content
            || data["truncated"] != false
            || data.get("binary").is_some_and(|v| v != false)
            || data.get("complete").is_some_and(|v| v != true);
        if !partial && let Some(hash) = revision {
            self.observed.insert(
                composed(path),
                Revision {
                    hash: hash.into(),
                    conditional_delete: data["conditional_delete"] == true,
                    content: Sha256::digest(content.as_bytes()).into(),
                    escaped: Sha256::digest(content.replace('<', "&lt;").replace('>', "&gt;"))
                        .into(),
                    reviewed: AtomicBool::new(!self.in_chat.load(Ordering::Relaxed)),
                },
            );
        }
        let mut result = answer(true, shown, "file");
        let suffix = if partial {
            "Truncated or incomplete. No update."
        } else {
            "Complete."
        };
        result["note"] = json!(format!(
            "Remote revision {}. {suffix}",
            revision.unwrap_or("unavailable")
        ));
        result["truncated"] = json!(partial);
        result["path"] = json!(path);
        result["revision"] = json!(revision);
        Ok(result)
    }

    fn listing(&self, path: &str, artifacts: bool, cancel: &AtomicBool) -> Result<Value> {
        let folders = if artifacts && path.is_empty() {
            CATEGORIES
                .iter()
                .map(|s| format!("artifacts/{s}"))
                .collect()
        } else {
            vec![path.to_string()]
        };
        let mut lines = Vec::new();
        let mut entries = Vec::new();
        let mut partial = false;
        for folder in folders {
            let data = match self.fetch_file("files", &folder, cancel) {
                Err(e) if artifacts && e.status == 404 => continue,
                result => result?,
            };
            partial |= data["truncated"] == true;
            for entry in data["entries"].as_array().ok_or_else(Failure::invalid)? {
                let file = entry["path"].as_str().ok_or_else(Failure::invalid)?;
                let item = entry["kind"].as_str().ok_or_else(Failure::invalid)?;
                if artifacts
                    && (item != "file"
                        || !valid_artifact(file)
                        || file.rsplit_once('/').map(|(p, _)| p) != Some(folder.as_str()))
                {
                    continue;
                }
                if !valid_path(file) || !matches!(item, "file" | "dir") {
                    partial = true;
                    continue;
                }
                let size = entry["size"].as_u64().ok_or_else(Failure::invalid)?;
                let line = if artifacts {
                    format!("- {file} ({}, {size} bytes)", kind(file))
                } else {
                    format!("{item:4} {file} ({size} B)")
                };
                entries.push(file.to_owned());
                lines.push(line);
            }
        }
        let listing = if lines.is_empty() {
            if artifacts {
                if path.is_empty() {
                    "No saved artifacts.".into()
                } else {
                    format!("No saved artifacts under {path}/.")
                }
            } else {
                "Workspace folder is empty.".into()
            }
        } else {
            lines.join("\n")
        };
        let shown = prefix(&listing, self.text_budget.saturating_sub(150));
        partial |= shown != listing;
        let count = shown
            .lines()
            .zip(&lines)
            .take_while(|(text, line)| *text == line.as_str())
            .count();
        entries.truncate(count);
        let mut result = answer(true, shown, "file");
        result["entries"] = json!(entries);
        result["truncated"] = json!(partial);
        result["note"] = json!(if partial {
            "Remote listing truncated."
        } else {
            "Remote listing complete."
        });
        Ok(result)
    }

    // A title, summary or clipped tool result must not enable a replacement.
    // Keep only digests of the previews while waiting for the model to see them.
    pub(crate) fn record_delivery(&self, messages: &Value) {
        self.in_chat.store(true, Ordering::Relaxed);
        if self.observed.is_empty() {
            return;
        }
        let Some(messages) = messages.as_array() else {
            return;
        };
        let start = messages
            .iter()
            .rposition(|m| m["role"] != "tool")
            .map_or(0, |i| i + 1);
        let calls = messages[..start]
            .last()
            .and_then(|m| m["tool_calls"].as_array());
        for message in &messages[start..] {
            let Some(raw) = message["content"].as_str() else {
                continue;
            };
            let path = if let Some(calls) = calls {
                let Some(call) = calls.iter().find(|call| {
                    call["id"] == message["tool_call_id"]
                        && call["function"]["name"] == "workspace_read"
                }) else {
                    continue;
                };
                let Ok(args) = serde_json::from_str::<Value>(
                    call["function"]["arguments"].as_str().unwrap_or_default(),
                ) else {
                    continue;
                };
                let Some(path) = args["path"].as_str() else {
                    continue;
                };
                Some(composed(path))
            } else {
                None
            };
            let raw_hash = Sha256::digest(raw);
            let escaped_hash = raw
                .strip_prefix("<data origin=\"file\">")
                .and_then(|data| data.split_once("</data>"))
                .map(|(escaped, _)| Sha256::digest(escaped));
            let json_hash = serde_json::from_str::<Value>(raw)
                .ok()
                .filter(|data| data["ok"] == true && data["truncated"] != true)
                .and_then(|data| data["text"].as_str().map(Sha256::digest));
            for (key, revision) in &self.observed {
                if path.as_ref().is_none_or(|name| name == key)
                    && (raw_hash.as_slice() == revision.content
                        || escaped_hash
                            .as_ref()
                            .is_some_and(|h| h.as_slice() == revision.escaped)
                        || json_hash
                            .as_ref()
                            .is_some_and(|h| h.as_slice() == revision.content))
                {
                    revision.reviewed.store(true, Ordering::Relaxed);
                }
            }
        }
    }

    fn consume(&mut self, path: &str, deleting: bool) -> Result<String> {
        let Some(revision) = self.observed.get(path) else {
            return Err(Failure::new(
                "stale",
                "Read the complete remote file with workspace_read first.",
            ));
        };
        // In an agent loop a read and a mutation in the same model response are not a review.
        if !revision.reviewed.load(Ordering::Relaxed) {
            return Err(Failure::new(
                "review_read",
                "Inspect the remote read in a separate step first.",
            ));
        }
        let revision = self.observed.remove(path).expect("observed revision");
        if deleting && !revision.conditional_delete {
            return Err(Failure::new(
                "blocked",
                "The server does not advertise conditional deletion. No file deleted.",
            ));
        }
        Ok(revision.hash)
    }

    fn mutate(
        &mut self,
        name: &str,
        path: &str,
        args: &Value,
        cancel: &AtomicBool,
    ) -> Result<Value> {
        let artifact = name.starts_with("artifact_");
        let deleting = name.ends_with("_delete");
        let overwrite = match args.get("overwrite") {
            None => false,
            Some(v) => v.as_bool().ok_or_else(invalid_args)?,
        };
        let content = if deleting {
            ""
        } else {
            args["content"].as_str().ok_or_else(invalid_args)?
        };
        if content.contains('\0')
            || content.chars().count() > MAX_CONTENT
            || (artifact && !deleting && (content.is_empty() || content.len() > MAX_CONTENT))
        {
            return Err(invalid_args());
        }
        let (endpoint, body) = if deleting {
            (
                "delete-if-current",
                json!({"path":path,"revision":self.consume(path,true)?}),
            )
        } else if overwrite || name == "artifact_update" {
            let revision = self.consume(path, false)?;
            if args.get("revision").is_some_and(|v| v != &revision) {
                return Err(Failure::new(
                    "stale",
                    "Revision changed. Read the remote file again.",
                ));
            }
            (
                "update",
                json!({"path":path,"revision":revision,"content":content}),
            )
        } else {
            self.observed.remove(path);
            (
                "create",
                json!({"path":path,"content":content,"overwrite":false}),
            )
        };
        let receipt = self.session.json(
            "POST",
            &format!("/gateway/v1/workspace/{endpoint}"),
            &body,
            cancel,
        )?;
        if receipt["ok"] == false
            || receipt.get("error").is_some()
            || if deleting {
                receipt["deleted"] != path
            } else {
                receipt["path"] != path || receipt["size"].as_u64() != Some(content.len() as u64)
            }
        {
            return Err(Failure::invalid());
        }
        let noun = if artifact { "artifact" } else { "remote" };
        let text = if deleting {
            format!("Deleted {noun} {path}.")
        } else {
            let verb = if name == "artifact_update" {
                "Updated"
            } else {
                "Saved"
            };
            format!("{verb} {noun} {path} ({} bytes).", content.len())
        };
        let mut result = answer(true, text, "tool_status");
        result["path"] = json!(path);
        Ok(result)
    }

    pub(crate) fn workspace(
        &mut self,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
    ) -> Result<Value> {
        if name == "artifact_list" {
            let path = match args.get("category") {
                Some(v) => format!(
                    "artifacts/{}",
                    v.as_str()
                        .filter(|s| CATEGORIES.contains(s))
                        .ok_or_else(invalid_args)?
                ),
                None => String::new(),
            };
            return self.listing(&path, true, cancel);
        }
        if name == "workspace_list" {
            let path = match args.get("path") {
                None => "",
                Some(v) => v.as_str().ok_or_else(invalid_args)?,
            };
            if !path.is_empty() && !valid_path(path) {
                return Err(invalid_args());
            }
            return self.listing(path, false, cancel);
        }
        let target;
        let path = if name == "artifact_create" {
            target = artifact_path(args).map_err(|_| invalid_args())?;
            &target
        } else {
            required(args, "path")?
        };
        if !valid_path(path) || (name.starts_with("artifact_") && !valid_artifact(path)) {
            return Err(invalid_args());
        }
        if name == "workspace_read" {
            // As given: a file whose stored name is decomposed opens under that name only.
            self.read(path, cancel)
        } else {
            self.mutate(name, &composed(path), args, cancel)
        }
    }
}
