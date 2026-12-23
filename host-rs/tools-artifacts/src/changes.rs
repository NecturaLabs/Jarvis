//! What the model gives for a new artifact or for a change to one, and the page that it makes.

use std::iter;

use jarvis_contracts::{
    LIMITS,
    artifacts::{extension, slug},
    words::hex,
};
use jarvis_reports::{Report, create, form, read, update};
use serde_json::{Map, Value, json};
use sha2::{Digest as _, Sha256};
use unicode_normalization::UnicodeNormalization as _;

use crate::{
    failed::{Failed, say},
    files::Files,
    is_page,
    shown::{Known, Pieces, python_json},
};

pub type Asked = Map<String, Value>;

const FIELDS: [&str; 4] = ["status", "facts", "sections", "sources"];
const LONGEST: usize = LIMITS.at("report").at("all_bytes").whole();

/// A text that was given, or an empty one.
pub fn words<'a>(args: &'a Asked, name: &str) -> &'a str {
    args.get(name).and_then(Value::as_str).unwrap_or_default()
}

/// What tells one version of an artifact from another.
pub fn stamp(text: &str) -> String {
    hex(&Sha256::digest(text))
}

pub fn new_path(args: &Asked) -> String {
    let extension = extension(words(args, "kind"), words(args, "language")).unwrap_or("txt");
    let name = slug(words(args, "title").nfkd());
    format!("artifacts/{}/{name}.{extension}", words(args, "category"))
}

/// The page of a new report or plan, and that the model knows all of it. Any other text is saved as it is.
pub fn made(args: &Asked) -> Result<Value, Failed> {
    let kind = words(args, "kind");
    let mut given = given(args, &FIELDS);
    let content = words(args, "content");
    if !matches!(kind, "report" | "plan") {
        if !given.is_empty() || content.is_empty() {
            return Err(Failed::new(say("only_content", &[("kind", kind)])));
        }
        return Ok(json!({}));
    }
    if args.contains_key("part") || args.contains_key("more") {
        return Err(Failed::new(say("whole", &[])));
    }
    let sections = given.get("sections").and_then(Value::as_array);
    if args.contains_key("content") || sections.is_none_or(Vec::is_empty) {
        return Err(Failed::new(say("only_sections", &[("kind", kind)])));
    }
    for name in ["kind", "title"] {
        given.insert(name.to_owned(), words(args, name).into());
    }
    let page = create(form(checked(given)?)?)?;
    let sections = read(&page)?.sections.into_iter().map(|one| one.name);
    let known: Vec<_> = iter::once(String::new()).chain(sections).collect();
    Ok(json!({
        "content": page,
        "path": new_path(args),
        "version": stamp(&page),
        "known": known,
    }))
}

/// The new page of a report or plan, and which of its sections the model knows.
pub fn changed(
    files: &Files<'_>,
    args: &Asked,
    known: &Known,
    room: usize,
) -> Result<Value, Failed> {
    let path = words(args, "path");
    let changes = given(args, &["title", FIELDS[0], FIELDS[1], FIELDS[2], FIELDS[3]]);
    if !is_page(path) {
        if !changes.is_empty() || words(args, "content").is_empty() {
            return Err(Failed::new(say("file_content", &[])));
        }
        return Ok(json!({}));
    }
    let page = files.read(path)?;
    let report = read(&page)?;
    if args.contains_key("content") || changes.is_empty() {
        return Err(Failed::new(say("changes", &[])));
    }
    let version = stamp(&page);
    let pieces = Pieces::of_report(&report, room);
    let seen = |name: &str| known.version == version && pieces.is_whole(name, &known.parts);
    if !seen("") {
        return Err(Failed::unseen("unseen"));
    }
    let new = update(&page, form(checked(changes)?)?)?;
    // The builder alone knows which section a name means, however it is written.
    let after = read(&new)?;
    let same = |old: &Report, new: &Report, name: &str| {
        let of = |report: &Report| report.sections.iter().find(|one| one.name == name).cloned();
        of(old) == of(new)
    };
    let mut before = report.sections.iter().map(|one| &*one.name);
    if before.any(|name| !seen(name) && !same(&report, &after, name)) {
        return Err(Failed::unseen("unseen_section"));
    }
    let names = after.sections.iter().map(|one| &*one.name);
    let known = names.filter(|name| seen(name) || !same(&report, &after, name));
    let known: Vec<_> = iter::once("").chain(known).collect();
    Ok(json!({
        "content": new,
        "built": version,
        "version": stamp(&new),
        "known": known,
    }))
}

fn given(args: &Asked, names: &[&str]) -> Asked {
    let there = names.iter().filter_map(|&name| {
        let value = args.get(name)?;
        Some((name.to_owned(), value.clone()))
    });
    there.collect()
}

/// The fields, unless they are more than any report may hold.
fn checked(fields: Asked) -> Result<Value, Failed> {
    let fields = Value::Object(fields);
    if python_json(&fields).len() > LONGEST {
        let limit = LONGEST.to_string();
        return Err(Failed::new(say("report_size", &[("limit", &limit)])));
    }
    Ok(fields)
}
