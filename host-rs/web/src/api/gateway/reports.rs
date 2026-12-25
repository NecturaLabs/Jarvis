//! The reports and plans of the terminal client. It sends what a page is made from, and the page is built here,
//! so a client of any age gets the design of today (ADR 0085).

use jarvis_contracts::artifacts::{LARGEST, is_path, kind};
use serde_json::{Map, Value, json};

use super::super::{
    Answer, Api, Asked, Halt, Said,
    artifacts::text,
    files::{Access, REVISION_MISSING, UNAVAILABLE, UPDATING, no, shown},
    known::Known,
};
use crate::{
    store::inside::Inside,
    workspace::{
        Done, Wrong,
        change::{renamed, saved},
        download,
    },
};

const FIELD: &str = "report";
const LARGEST_REPORT: usize = jarvis_contracts::LIMITS
    .at("report")
    .at("all_bytes")
    .whole();
/// The same with each byte of it escaped.
const LARGEST_AS_SENT: usize = 6 * LARGEST_REPORT;

/// The fields of a large body, with all that its report holds. One that is too long is only that: as
/// values it could take many times its bytes.
pub fn whole(mut known: Known<'_>) -> serde_json::Result<Map<String, Value>> {
    let report = known.take(FIELD);
    let mut body = known.plain()?;
    if let Some(report) = report {
        let report = if report.get().len() > LARGEST_AS_SENT {
            Value::String(" ".repeat(LARGEST_REPORT)) // which the builder says is too long
        } else {
            serde_json::from_str(report.get())?
        };
        body.insert(FIELD.to_owned(), report);
    }
    Ok(body)
}

/// Whether a file is a web page among the artifacts. What saves the file says where it is `kept`: a
/// path can be sent in many ways. One where no file can be is no page, and is refused as any other.
pub fn is_page(kept: Done<String>) -> bool {
    kept.is_ok_and(|path| path.starts_with("artifacts/") && kind(&path) == "html")
}

/// What is said to a web page for the artifacts that comes as a file: its content could be anything.
pub fn no_page() -> Said {
    bad("page")
}

fn bad(name: &str) -> Said {
    no((400, text(name)))
}

/// What the builder says to a call, or why there is nothing.
fn asked_for(call: &str, args: Value, field: &str) -> Result<Value, Said> {
    let mut said = jarvis_reports::call(call, args).unwrap_or_default();
    match said["failed"]["kind"].as_str() {
        None => Ok(said["done"][field].take()),
        Some("not_built") => Err(bad("not_built")),
        Some(_) => Err(no((
            400,
            said["failed"]["text"].as_str().unwrap_or_default(),
        ))),
    }
}

impl Api {
    pub(super) fn create_or_build(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let build = |_: &str, report| Ok(asked_for("report_create", report, "page"));
        match self.with_page(asked, profile, true, build)? {
            Ok(None) => self.create_file(asked, profile),
            Ok(Some(body)) => self.create_file(&Asked { body, ..*asked }, profile),
            Err(refused) => Ok(shown(asked, refused)),
        }
    }

    /// The change is made to the page of the `revision`, and saved only while that is the newest.
    pub(super) fn update_or_build(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let build = |path: &str, changes| {
            let Some(revision) = asked.words("revision") else {
                return Ok(Err(no(REVISION_MISSING)));
            };
            let root = match self.workspace(profile, false)?.0 {
                Access::Folder(root, _) => root,
                Access::Refused(why) => return Ok(Err(no(why))),
            };
            let page = match download::whole(&root, path, LARGEST, Some(revision)) {
                Ok(page) => String::from_utf8(page).ok(),
                Err(Wrong::Stale) => return Ok(Err(no(UPDATING.stale))),
                Err(_) => None,
            };
            let Some(page) = page else {
                return Ok(Err(no(UPDATING.other)));
            };
            let args = json!({"page": page, "changes": changes});
            Ok(asked_for("report_update", args, "page"))
        };
        match self.with_page(asked, profile, false, build)? {
            Ok(None) => self.update_file(asked, profile),
            Ok(Some(body)) => self.update_file(&Asked { body, ..*asked }, profile),
            Err(refused) => Ok(shown(asked, refused)),
        }
    }

    /// A new name makes no file a web page among the artifacts: its content could be anything.
    pub(super) fn rename_no_page(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let words = |name| asked.words(name).unwrap_or_default();
        let (path, name) = (words("path"), words("name"));
        if !is_page(saved(path)) && is_page(renamed(path, name)) {
            return Ok(shown(asked, bad("page")));
        }
        self.rename_file(asked, profile)
    }

    /// The body with the page that its report makes, or None when it brings its own content.
    fn with_page(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        creates: bool,
        build: impl FnOnce(&str, Value) -> Result<Result<Value, Said>, Halt>,
    ) -> Result<Result<Option<Map<String, Value>>, Said>, Halt> {
        let path = asked.words("path").unwrap_or_default();
        let Some(report) = asked.body.get(FIELD) else {
            return Ok(if is_page(saved(path)) {
                Err(bad("old_client")) // one of today sends what the page is made from
            } else {
                Ok(None)
            });
        };
        if !self.has_workspaces()? {
            return Ok(Err(no(UNAVAILABLE)));
        }
        if !is_path(path) || kind(path) != "html" || asked.body.contains_key("content") {
            return Ok(Err(bad("path_shape")));
        }
        if let Some(refused) = self.refused_early(asked, profile, creates)? {
            return Ok(Err(refused));
        }
        Ok(build(path, report.clone())?.map(|page| {
            let mut body = asked.body.clone();
            body.remove(FIELD);
            body.remove("encoding");
            body.insert("content".to_owned(), page);
            Some(body)
        }))
    }

    pub(super) fn file_with_report(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        self.files_with(asked, profile, false, Some((FIELD, report_of)))
    }
}

/// How many pages of a folder are read to say what they are.
const MOST_NAMED: usize = 100;

/// Says of each page in a list of artifacts whether it is a report or a plan. Any other page there was
/// not built here, so it cannot be changed as one.
pub fn name_kinds(root: &Inside, list: &mut Map<String, Value>) {
    let entries = list.get_mut("entries").and_then(Value::as_array_mut);
    let rows = entries
        .into_iter()
        .flatten()
        .filter_map(Value::as_object_mut);
    let pages = rows.filter(|row| {
        let path = row.get("path").and_then(Value::as_str).unwrap_or_default();
        is_path(path) && kind(path) == "html"
    });
    let mut is_all = true;
    for (at, row) in pages.enumerate() {
        if at == MOST_NAMED {
            is_all = false;
            break;
        }
        if let Some(mut report) = report_of(root, row) {
            row.insert("artifact".to_owned(), report["kind"].take());
        }
    }
    list.insert("artifact_kinds".to_owned(), is_all.into());
}

/// What the page of a report was made from. A file that is shown as no text has none.
fn report_of(root: &Inside, file: &Map<String, Value>) -> Option<Value> {
    let path = file.get("path")?.as_str()?;
    let revision = file.get("revision")?.as_str()?;
    if !is_path(path) || kind(path) != "html" || file.get("binary") == Some(&Value::Bool(true)) {
        return None;
    }
    let page = download::whole(root, path, LARGEST, Some(revision)).ok()?;
    let page = String::from_utf8(page).ok()?;
    asked_for("report_read", json!({"page": page}), FIELD).ok()
}
