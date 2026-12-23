//! What a file tool answers with: rows and the files they stand for, kept together until it is known
//! which rows fit.

use std::path::Path;

use jarvis_tools_web::text::inert_chars;
use serde::Serialize;

use crate::{facts::say, names::text};

/// What the model gets, and what Jarvis itself says or remembers of it.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct Found {
    pub text: String,
    /// Jarvis's own words beside it, outside the marks for text that others wrote.
    pub note: String,
    /// Said aloud, where that is something else than the text.
    pub spoken: String,
    /// Only what a file itself says, without names and headings.
    pub prose: String,
    /// The file or folder that this is about.
    pub report: String,
    pub truncated: bool,
    pub entries: Vec<Entry>,
    /// What a picture is called for the model, and the picture as a data URL.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub look: Option<(String, String)>,
}

/// A file named in a result, by the exact path that was used.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Entry {
    /// Empty, as is the namespace, for one whose name is not text: other names look the same.
    pub path: String,
    pub source: &'static str,
    /// The workspace, since a name says little without it.
    pub namespace: String,
    /// As the result shows it.
    pub spelling: String,
}

impl Entry {
    pub fn new(
        path: &Path,
        source: &'static str,
        workspace: Option<&Path>,
        spelling: &str,
    ) -> Self {
        let known = path.to_str();
        let within = workspace.filter(|_| known.is_some());
        Self {
            path: known.unwrap_or_default().to_owned(),
            source,
            namespace: within
                .map(|folder| text(folder.as_os_str()))
                .unwrap_or_default(),
            spelling: spelling.to_owned(),
        }
    }
}

/// One line of a result.
#[derive(Clone, Debug)]
pub struct Row {
    pub text: String,
    pub entry: Option<Entry>,
    pub prose: String,
}

/// The rows that fit in `room` characters, and always one.
fn fitting(rows: Vec<Row>, mut room: i64) -> Vec<Row> {
    let mut rows = rows.into_iter();
    let mut fit: Vec<Row> = rows.next().into_iter().collect();
    room -= fit.first().map_or(0, |row| size(&row.text) + 1);
    fit.extend(rows.take_while(|row| {
        room -= size(&row.text) + 1;
        room >= 0
    }));
    fit
}

/// How long a text is once it is marked as another's.
pub fn size(text: &str) -> i64 {
    i64::try_from(inert_chars(text)).unwrap_or(i64::MAX)
}

/// A folder's rows, of which `total` could be shown. `more` says that it holds more than was read.
pub fn listing(head: String, rows: Vec<Row>, total: usize, room: i64, more: bool) -> Found {
    let rows = fitting(rows, room);
    let left = total - rows.len();
    let mut lines = vec![head];
    let mut entries = Vec::with_capacity(rows.len());
    for row in rows {
        lines.push(row.text);
        entries.extend(row.entry);
    }
    if entries.is_empty() {
        lines.push(say("listed", "nothing", &[]));
    }
    if left > 0 {
        lines.push(say("listed", "rest", &[("count", &left.to_string())]));
    }
    Found {
        text: lines.join("\n"),
        truncated: more || left > 0,
        entries,
        ..Found::default()
    }
}

/// What a search found. The notes say what is not shown, and why.
pub fn matches(
    head: String,
    rows: Vec<Row>,
    room: i64,
    mut notes: Vec<String>,
    cut: bool,
) -> Found {
    let total = rows.len();
    let rows = fitting(rows, room);
    let left = total - rows.len();
    if left > 0 {
        let left = left.to_string();
        notes.insert(0, say("searched", "hidden_lines", &[("count", &left)]));
    }
    let (mut lines, mut prose) = (vec![head], Vec::new());
    let mut entries: Vec<Entry> = Vec::new();
    for row in rows {
        lines.push(row.text);
        if !row.prose.is_empty() {
            prose.push(row.prose);
        }
        // The rows of one file stand together.
        entries.extend(row.entry.filter(|entry| entries.last() != Some(entry)));
    }
    Found {
        text: lines.join("\n"),
        truncated: cut || !notes.is_empty(),
        note: notes.join(" "),
        prose: prose.join("\n"),
        entries,
        ..Found::default()
    }
}
