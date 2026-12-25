use std::sync::atomic::{AtomicBool, Ordering};

use jarvis_contracts::{
    LIMITS, TEXTS,
    artifacts::{
        CATEGORIES, LARGEST as MAX_CONTENT, LONGEST_TITLE, extension, is_path as is_artifact, kind,
        slug,
    },
};
use reqwest::Url;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use unicode_normalization::UnicodeNormalization;

use crate::{
    Gateway,
    http::{Failure, Result},
    tools::{answer, invalid_args, required},
};

const MAX_PATH: usize = LIMITS.at("file_path").at("characters").whole();
const NO_CONTENT: &str = TEXTS.at("files").at("content").words();
const NO_ARTIFACTS: &str = TEXTS.at("artifact_tools").at("none").words();
const ONLY_SECTIONS: &str = TEXTS.at("artifact_tools").at("only_sections").words();
const NO_PAGE: &str = TEXTS.at("artifacts").at("page").words();
const MAX_DEPTH: usize = LIMITS.at("file_path").at("depth").whole();

pub(crate) struct Revision {
    hash: String,
    conditional_delete: bool,
    content: [u8; 32],
    escaped: [u8; 32],
    reviewed: AtomicBool,
}

pub(crate) fn valid_path(path: &str) -> bool {
    path.chars().count() <= MAX_PATH
        && path.split('/').count() <= MAX_DEPTH
        && !path.contains('\\')
        && !path
            .chars()
            .any(|c| c.is_control() || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'))
        && path.split('/').all(|s| !matches!(s, "" | "." | ".."))
}

/// A path as the server writes it: accents joined to their letters (NFC).
pub(crate) fn composed(path: &str) -> String {
    path.nfc().collect()
}

/// Resolve the exact path for an artifact_create approval before dispatch.
pub fn artifact_path(args: &Value) -> std::result::Result<String, String> {
    let title = required(args, "title")?;
    let category = required(args, "category")?;
    if title.chars().count() > LONGEST_TITLE || !CATEGORIES.contains(&category) {
        return Err(invalid_args().into());
    }
    let slug = slug(title.nfkd());
    let ext = extension(
        required(args, "kind")?,
        args["language"].as_str().unwrap_or(""),
    )
    .ok_or_else(invalid_args)?;
    Ok(format!("artifacts/{category}/{slug}.{ext}"))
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

/// What a report or plan is made from, beside its title and kind.
const REPORT: [&str; 4] = ["status", "facts", "sections", "sources"];

/// What the server builds the page of a report from, or changes in it.
fn fields(name: &str, args: &Value) -> Result<Value> {
    let is_new = name == "artifact_create";
    let named = if is_new {
        &["kind", "title"][..]
    } else {
        &["title"]
    };
    let fields: serde_json::Map<_, _> = named
        .iter()
        .chain(&REPORT)
        .filter_map(|field| Some(((*field).to_owned(), args.get(field)?.clone())))
        .collect();
    if args.get("content").is_some()
        || fields.is_empty()
        || is_new && fields.get("sections").is_none()
    {
        return Err(Failure::new(
            "invalid",
            ONLY_SECTIONS.replace("{kind}", "report or plan"),
        ));
    }
    if is_new && args["overwrite"] == true {
        return Err(Failure::new(
            "invalid",
            "Read the report with workspace_read and change it with artifact_update.",
        ));
    }
    Ok(fields.into())
}

impl Gateway {
    /// The address of a route for this path.
    pub(crate) fn route_of(&self, endpoint: &str, path: &str) -> Result<String> {
        let mut route = format!("/gateway/v1/workspace/{endpoint}");
        if !path.is_empty() {
            let mut base = Url::parse(self.server()).map_err(|_| invalid_args())?;
            base.query_pairs_mut().append_pair("path", path);
            route.push('?');
            route.push_str(base.query().ok_or_else(invalid_args)?);
        }
        Ok(route)
    }

    pub(crate) fn fetch_file(
        &self,
        endpoint: &str,
        path: &str,
        cancel: &AtomicBool,
    ) -> Result<Value> {
        let route = self.route_of(endpoint, path)?;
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
        // The page of a report is shown as what it was made from: that is what can be changed.
        let report = data["report"]
            .is_object()
            .then(|| data["report"].to_string());
        let page = data["content"].as_str().ok_or_else(Failure::invalid)?;
        let content = report.as_deref().unwrap_or(page);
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
            || report.is_none()
                && (data["truncated"] != false
                    || data.get("binary").is_some_and(|v| v != false)
                    || data.get("complete").is_some_and(|v| v != true));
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
                        || !is_artifact(file)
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
                    NO_ARTIFACTS.into()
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
        if !artifact && !deleting && path.starts_with("artifacts/") && kind(path) == "html" {
            return Err(Failure::new("blocked", NO_PAGE));
        }
        let report = if artifact && !deleting && kind(path) == "html" {
            Some(fields(name, args)?)
        } else if REPORT.iter().any(|field| args.get(field).is_some()) {
            return Err(Failure::new(
                "invalid",
                "Give this file its text in content.",
            ));
        } else {
            None
        };
        let content = if deleting || report.is_some() {
            ""
        } else {
            args["content"].as_str().ok_or_else(invalid_args)?
        };
        if content.contains('\0')
            || content.chars().count() > MAX_CONTENT
            || (artifact
                && !deleting
                && report.is_none()
                && (content.is_empty() || content.len() > MAX_CONTENT))
        {
            return Err(invalid_args());
        }
        let built = report.is_some();
        let (endpoint, mut body) = if deleting {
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
        if let (Some(report), Some(body)) = (report, body.as_object_mut()) {
            body.remove("content");
            body.insert("report".to_owned(), report);
        }
        let receipt = self.session.json(
            "POST",
            &format!("/gateway/v1/workspace/{endpoint}"),
            &body,
            cancel,
        ).map_err(|mut refused| {
            // A server that builds no pages misses the content.
            if built && refused.message == NO_CONTENT {
                refused.message = "This Jarvis server is too old to build reports and plans, so nothing was saved. Offer Markdown instead.".into();
            }
            refused
        })?;
        if receipt["ok"] == false
            || receipt.get("error").is_some()
            || if deleting {
                receipt["deleted"] != path
            } else {
                receipt["path"] != path
                    || !built && receipt["size"].as_u64() != Some(content.len() as u64)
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
            let size = receipt["size"].as_u64().unwrap_or_default();
            format!("{verb} {noun} {path} ({size} bytes).")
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
        if !valid_path(path) || (name.starts_with("artifact_") && !is_artifact(path)) {
            return Err(invalid_args());
        }
        if name == "workspace_rename" {
            return self.rename(path, required(args, "name")?, cancel);
        }
        if name == "workspace_read" {
            // As given: a file whose stored name is decomposed opens under that name only.
            self.read(path, cancel)
        } else {
            self.mutate(name, &composed(path), args, cancel)
        }
    }
}
