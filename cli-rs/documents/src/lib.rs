//! Local, create-only document tools. The caller owns project trust, instruction
//! provenance, blocked operations, and the private approval UI.
#![forbid(unsafe_code)]

mod files;
mod forms;
mod matches;
mod office;
#[cfg(target_os = "linux")]
mod raster;

use jarvis_contracts::TEXTS;
use matches::{Counts, Field};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::HashSet,
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
const MAX_BYTES: usize = 16 * 1024 * 1024;
const MARKER: &str = "[REDACTED]";

fn require(valid: bool) -> Result<()> {
    valid
        .then_some(())
        .ok_or_else(|| "unsupported document or request".into())
}

/// Whether nobody wants the document any more.
pub type Over<'a> = &'a (dyn Fn() -> bool + Sync);

fn active(over: Over<'_>) -> Result<()> {
    require(!over())
}

/// What the text of a document that was made begins with.
pub const MADE: &str = "New local copy verified. ";
/// The rights of a folder that is made for a document in someone's own project.
const FOLDERS: u32 = 0o755;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Create {
    output: String,
    title: String,
    fields: Vec<Entry>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Entry {
    name: String,
    value: Option<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Edit {
    path: String,
    output: String,
    changes: Vec<Change>,
}

#[derive(Deserialize, PartialEq, Eq, Clone, Copy)]
#[serde(rename_all = "lowercase")]
enum Action {
    Set,
    Clear,
    Add,
    Remove,
    Replace,
    Redact,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Change {
    action: Action,
    target: String,
    value: Option<String>,
    page: Option<u32>,
    x: Option<u32>,
    y: Option<u32>,
    width: Option<u32>,
}

impl Change {
    fn value(&self) -> &str {
        if self.action == Action::Redact {
            MARKER
        } else {
            self.value.as_deref().unwrap_or("")
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Redact {
    path: String,
    output: String,
    fields: Vec<Field>,
}

enum Request {
    Create(Create),
    Edit(Edit),
    Redact(Redact),
}

fn valid(s: &str, min: usize, max: usize) -> bool {
    (min..=max).contains(&s.chars().count())
        && !s.chars().any(|c| {
            (c.is_control() && !matches!(c, '\t' | '\r' | '\n'))
                || matches!(c,'\u{202a}'..='\u{202e}'|'\u{2066}'..='\u{2069}'|'\u{fffe}'|'\u{ffff}')
        })
}

fn parse(name: &str, args: &Value) -> Result<Request> {
    require(available(name))?;
    let items = if name == "edit_document" {
        &args["changes"]
    } else {
        &args["fields"]
    };
    let array = items.as_array().ok_or("missing items")?;
    let max = match name {
        "edit_document" => 32,
        "create_document" => 16,
        _ => 4,
    };
    require((1..=max).contains(&array.len()))?;
    for item in array {
        if name.starts_with("redact_") {
            require(item.is_string())?;
        } else {
            let obj = item.as_object().ok_or("expected a named field or change")?;
            require(!obj.values().any(Value::is_null))?;
        }
    }
    Ok(match name {
        "create_document" => {
            let create = Create::deserialize(args)?;
            let mut names = HashSet::new();
            require(
                valid(&create.title, 1, 80)
                    && create.fields.iter().all(|f| {
                        valid(&f.name, 1, 64)
                            && names.insert(&f.name)
                            && f.value.as_deref().is_none_or(|s| valid(s, 0, 512))
                    }),
            )?;
            Request::Create(create)
        }
        "edit_document" => {
            let edit = Edit::deserialize(args)?;
            for c in &edit.changes {
                require(
                    valid(&c.target, 1, 512) && c.value.as_deref().is_none_or(|s| valid(s, 0, 512)),
                )?;
                require(
                    c.page != Some(0)
                        && c.width != Some(0)
                        && [c.page, c.x, c.y, c.width]
                            .into_iter()
                            .flatten()
                            .all(|x| x <= 14400),
                )?;
                match c.action {
                    Action::Set | Action::Replace => require(c.value.is_some())?,
                    Action::Redact | Action::Remove | Action::Clear => {
                        require(c.value.as_deref().unwrap_or("").is_empty())?
                    }
                    Action::Add => {}
                }
            }
            Request::Edit(edit)
        }
        _ => Request::Redact(Redact::deserialize(args)?),
    })
}

/// Only automatic PDF redaction requires external, sandboxed readers.
pub fn available(name: &str) -> bool {
    match name {
        "create_document" | "edit_document" | "redact_docx" | "redact_xlsx" => true,
        #[cfg(target_os = "linux")]
        "redact_pdf" => raster::available(),
        _ => false,
    }
}

/// The approval callback receives the exact action once. Treat its payload as
/// private. Only a literal "once" permits the write. Never log parser errors,
/// paths or field data in the returned model-visible result.
pub fn execute(
    root: &Path,
    name: &str,
    args: &Value,
    cancel: &AtomicBool,
    approve: &mut dyn FnMut(Value) -> String,
) -> Value {
    execute_checked(root, name, args, cancel, approve, &mut || true)
}

/// Revalidate the caller's live project grant and record a pending operation
/// after conversion and immediately before the exclusive publication.
pub fn execute_checked(
    root: &Path,
    name: &str,
    args: &Value,
    cancel: &AtomicBool,
    approve: &mut dyn FnMut(Value) -> String,
    authorize: &mut dyn FnMut() -> bool,
) -> Value {
    let over = || cancel.load(Ordering::Acquire);
    make(root, name, args, &over, FOLDERS, approve, authorize)
}

/// As `execute_checked`, for a caller that knows otherwise whether it is `over`. It asks nobody
/// here, and `folders` are the rights of the folders that are made.
pub fn execute_here(
    root: &Path,
    name: &str,
    args: &Value,
    over: Over<'_>,
    folders: u32,
    authorize: &mut dyn FnMut() -> bool,
) -> Value {
    let approve = &mut |_| "once".to_owned();
    make(root, name, args, over, folders, approve, authorize)
}

fn make(
    root: &Path,
    name: &str,
    args: &Value,
    over: Over<'_>,
    folders: u32,
    approve: &mut dyn FnMut(Value) -> String,
    authorize: &mut dyn FnMut() -> bool,
) -> Value {
    match run(root, name, args, over, folders, approve, authorize) {
        Ok(result) => result,
        Err(_) if over() => {
            json!({"ok":false,"reason":"cancelled","text":"Document change cancelled. Stop."})
        }
        Err(_) => {
            const UNVERIFIED: &str = TEXTS.at("document").at("unverified").words();
            json!({"ok":false,"reason":"invalid","text":UNVERIFIED})
        }
    }
}

fn run(
    root: &Path,
    name: &str,
    args: &Value,
    over: Over<'_>,
    folders: u32,
    approve: &mut dyn FnMut(Value) -> String,
    authorize: &mut dyn FnMut() -> bool,
) -> Result<Value> {
    active(over)?;
    let request = parse(name, args)?;
    let (source, output) = match &request {
        Request::Create(c) => (None, &c.output),
        Request::Edit(e) => (Some(&e.path), &e.output),
        Request::Redact(r) => (Some(&r.path), &r.output),
    };
    let output = files::relative(output)?;
    let source = source.map(|s| files::relative(s)).transpose()?;
    let ext = output
        .extension()
        .and_then(|x| x.to_str())
        .ok_or("extension")?
        .to_ascii_lowercase();
    const KINDS: [&str; 3] = jarvis_contracts::CHOICES.at("document_type").list();
    require(
        KINDS.contains(&ext.as_str())
            && source.is_none_or(|s| {
                s.extension()
                    .is_some_and(|x| x.eq_ignore_ascii_case(ext.as_str()))
            })
            && name.strip_prefix("redact_").is_none_or(|kind| kind == ext),
    )?;
    let target = files::Copy::prepare(root, source, output)?;
    active(over)?;
    let prompt = json!({"kind":"document","text":format!("{name} {args}"),"path":output,"choices":["deny","once"]});
    if approve(prompt) != "once" {
        return Ok(json!({"ok":false,"reason":"denied","text":"Document change refused. Stop."}));
    }
    active(over)?;
    target.check()?;
    active(over)?;
    let input = target.data();
    let mut result = json!({"ok":true,"reason":"","acted":true,"dispatched":true});
    let (data, report) = match &request {
        Request::Create(c) => {
            let bytes = if ext == "pdf" {
                forms::create(c)?
            } else {
                office::create(&ext, c)?
            };
            (
                bytes,
                format!("Created {ext} with {} editable fields.", c.fields.len()),
            )
        }
        Request::Edit(e) => {
            let bytes = if ext == "pdf" {
                forms::edit(input, &e.changes)?
            } else {
                office::edit(input, &ext, &e.changes)?
            };
            (
                bytes,
                format!(
                    "Applied {} changes. Source unchanged. Check layout before sharing.",
                    e.changes.len()
                ),
            )
        }
        Request::Redact(r) => {
            let mut counts: Counts = r.fields.iter().copied().map(|f| (f, 0)).collect();
            let (bytes, units, kind) = match ext.as_str() {
                #[cfg(target_os = "linux")]
                "pdf" => raster::redact(input, &mut counts, over)?,
                "docx" | "xlsx" => office::redact(input, &ext, &mut counts)?,
                _ => return Err("unavailable".into()),
            };
            require(counts.values().all(|n| *n > 0))?;
            let changes = counts
                .iter()
                .map(|(f, n)| format!("{} {n}", f.name()))
                .collect::<Vec<_>>()
                .join(", ");
            result["counts"] = json!(counts);
            result["units"] = json!(units);
            (
                bytes,
                format!(
                    "{units} {kind} Matches removed: {changes}. Original unchanged. Review for missed formats before sharing."
                ),
            )
        }
    };
    active(over)?;
    target.check()?;
    require(authorize())?;
    target.publish(&data, over, folders)?;
    result["text"] = json!(format!("{MADE}{report}"));
    Ok(result)
}
