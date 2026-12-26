//! The files of an account's workspace. What is done to a file is in `workspace`; here is who may, how much, and what the page is told.

use std::{
    path::Path,
    sync::{Arc, LazyLock, atomic::Ordering},
    time::Duration,
};

use base64::{
    Engine as _,
    alphabet::STANDARD,
    engine::{DecodePaddingMode, GeneralPurpose, GeneralPurposeConfig},
};
use bytes::Bytes;
use fancy_regex::Regex;
use http::StatusCode;
use serde_json::{Map, Value, json};
use tokio::{
    sync::{OwnedSemaphorePermit, mpsc},
    task::spawn_blocking,
};
use unicode_normalization::UnicodeNormalization as _;

use super::{Answer, Api, Asked, Content, Halt, Said, gateway};
use crate::{
    door::Call,
    link::Question,
    query::Query,
    runs::Editing,
    store::{clock, inside::Inside, usage::Way},
    workspace::{
        self, LARGEST_FILE, LARGEST_PREVIEW, Wrong, change,
        download::{self, Download, PIECE, WORKSPACE, Walking},
        looked::{self, Looked, NOT_CHECKED},
        waiting,
    },
};

/// What a change to a file or an artifact may say. Of a `report` more than its shape is read.
pub const FIELDS: [&str; 14] = [
    "path",
    "name",
    "content",
    "report",
    "encoding",
    "revision",
    "version",
    "complete",
    "overwrite",
    "recursive",
    "title",
    "category",
    "kind",
    "language",
];
const EDITED: &str = "Edited workspace";
const MOST_FIELDS: usize = 4;
/// A download of more files, bytes or names than this waits for its turn: whoever reads slowly
/// keeps its connection for as long.
const LARGE_FILES: usize = 1000;
const LARGE_BYTES: i64 = 50 * 1024 * 1024;
/// The names of its files are held in memory until it is sent.
const LARGE_NAMES: usize = 1024 * 1024;
/// How long a folder to send waits until others are listed, and a site to build until others are built.
pub(super) const PATIENCE: Duration = Duration::from_secs(5);

/// What the page is told, from `contracts/texts.json`.
const fn text(name: &str) -> &'static str {
    jarvis_contracts::TEXTS.at("files").at(name).words()
}

pub(super) const UNAVAILABLE: (u16, &str) = (404, text("unavailable"));
pub(super) const REVISION_MISSING: (u16, &str) = (400, text("revision_missing"));
const NOT_MOUNTED: (u16, &str) = (503, text("not_mounted"));
const BUSY: (u16, &str) = (409, text("busy"));
pub(super) const UNREADABLE: (u16, &str) = (404, text("unreadable"));
const NO_SUCH_CONTENT: (u16, &str) = (400, text("content"));

/// What goes with a file that is read, and its name in the answer. It counts together with the text:
/// both are sent, or neither.
pub(super) type Beside = (
    &'static str,
    fn(&Inside, &Map<String, Value>) -> Option<Value>,
);

/// What a file is that was read or changed, or why it was not.
pub(super) type Changed = Result<Result<Map<String, Value>, Said>, Halt>;

/// Files that another process or request may change now are the caller's alone while this lives.
pub(super) enum Access {
    Folder(Inside, Option<Editing>),
    Refused((u16, &'static str)),
}

pub(super) fn no((status, words): (u16, &str)) -> Said {
    Said::error(code(status), words)
}

fn coded((status, words): (u16, &str), why: &str) -> Said {
    Said::json(code(status), &json!({"error": words, "code": why}))
}

fn code(status: u16) -> StatusCode {
    StatusCode::from_u16(status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR)
}

fn incomplete() -> Said {
    let words = text("not_whole");
    coded((409, words), "incomplete_read")
}

/// What a change says of each kind of error: a file that changed, one in the way, a request that
/// cannot be, a file that is too large, and any other.
pub(super) struct Words {
    pub(super) stale: (u16, &'static str),
    exists: (u16, &'static str),
    value: (u16, &'static str),
    large: (u16, &'static str),
    pub(super) other: (u16, &'static str),
}

const NEVER: (u16, &str) = (500, "");

impl Words {
    pub(super) fn of(&self, wrong: &Wrong) -> Said {
        match wrong {
            Wrong::Stale => coded(self.stale, "stale_revision"),
            Wrong::Exists => no(self.exists),
            Wrong::Busy => no(BUSY),
            Wrong::Value => no(self.value),
            Wrong::TooLarge => no(self.large),
            Wrong::Io => no(self.other),
        }
    }
}

const TOO_LARGE: (u16, &str) = (413, text("upload_large"));

const SAVING: Words = Words {
    stale: (409, text("save_stale")),
    exists: (404, text("save_failed")),
    value: (400, text("save_text")),
    large: (413, "This file is too large to edit here (128 KB limit)."),
    other: (404, text("save_failed")),
};
pub(super) const SAVING_ARTIFACT: Words = Words {
    large: (413, "This file is too large to edit here (256 KB limit)."),
    ..SAVING
};
pub(super) const CREATING: Words = Words {
    stale: (409, text("create_stale")),
    exists: (409, text("create_exists")),
    value: (400, text("create_invalid")),
    large: NEVER,
    other: (400, text("create_failed")),
};
pub(super) const UPDATING: Words = Words {
    stale: (409, text("update_stale")),
    exists: (404, text("update_failed")),
    value: (400, text("create_invalid")),
    large: NEVER,
    other: (404, text("update_failed")),
};
const DELETING: Words = Words {
    stale: (409, text("delete_stale")),
    exists: (404, text("delete_failed")),
    value: (400, text("delete_invalid")),
    large: NEVER,
    other: (404, text("delete_failed")),
};
const RENAMING: Words = Words {
    stale: (409, text("rename_stale")),
    exists: (409, text("rename_exists")),
    value: (400, text("rename_invalid")),
    large: NEVER,
    other: (404, text("rename_failed")),
};
const DOWNLOADING: Words = Words {
    stale: (404, text("download_failed")),
    exists: (404, text("download_failed")),
    value: (404, text("download_failed")),
    large: (413, text("download_large")),
    other: (404, text("download_failed")),
};

/// Which version of the requests the page speaks. The second must say which file it read.
pub(super) fn contract(body: &Map<String, Value>, creates: bool) -> Result<bool, Said> {
    let version = match body.get("version") {
        None => 1,
        Some(version) => version.as_i64().unwrap_or_default(),
    };
    if !matches!(version, 1 | 2) {
        return Err(no((400, text("version"))));
    }
    let is_second = version == 2;
    if creates {
        let replaces = is_second && body.get("overwrite").is_some_and(is_true);
        if body.contains_key("revision") || replaces {
            return Err(no((400, text("use_update"))));
        }
        return Ok(is_second);
    }
    if body
        .get("complete")
        .is_some_and(|complete| *complete != json!(true))
    {
        return Err(incomplete());
    }
    let revision = body.get("revision");
    if !is_second {
        return match revision {
            Some(revision) if !revision.is_string() => Err(no((400, text("revision")))),
            _ => Ok(false),
        };
    }
    if revision.and_then(Value::as_str).is_none_or(str::is_empty) {
        let words = text("read_first");
        return Err(coded((428, words), "revision_required"));
    }
    Ok(true)
}

/// Whether Python takes a value for true.
pub(super) fn is_true(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(is) => *is,
        Value::Number(number) => number.as_f64() != Some(0.0),
        Value::String(words) => !words.is_empty(),
        Value::Array(list) => !list.is_empty(),
        Value::Object(map) => !map.is_empty(),
    }
}

/// A field that is true or false, `None` for anything else.
fn flag(body: &Map<String, Value>, name: &str) -> Option<bool> {
    body.get(name).map_or(Some(false), Value::as_bool)
}

/// The bytes a file is made of.
fn content(body: &Map<String, Value>) -> Option<Vec<u8>> {
    /// As Python: the bits left over in the last letter are not looked at.
    const PLAIN: GeneralPurpose = GeneralPurpose::new(
        &STANDARD,
        GeneralPurposeConfig::new()
            .with_decode_allow_trailing_bits(true)
            .with_decode_padding_mode(DecodePaddingMode::RequireCanonical),
    );
    let content = body.get("content")?.as_str()?;
    match body.get("encoding").map_or(Some("utf-8"), Value::as_str)? {
        "utf-8" => Some(content.as_bytes().to_vec()),
        "base64" => PLAIN.decode(content).ok(),
        _ => None,
    }
}

/// The value of a field of the query, "" without one. `None` when it is there more than once.
pub(super) fn field<'a>(query: &'a Query, name: &str) -> Option<&'a str> {
    if query.has(name) {
        query.only(name)
    } else {
        Some("")
    }
}

impl Api {
    /// Whether accounts have workspaces here.
    pub(super) fn has_workspaces(&self) -> anyhow::Result<bool> {
        if self.has_workspaces.load(Ordering::Relaxed) {
            return Ok(true);
        }
        let has = self.ask(Question::Workspaces)? == json!(true);
        self.has_workspaces.store(has, Ordering::Relaxed);
        Ok(has)
    }

    /// The account's workspace to read, and the bytes in use there when that `counts`.
    pub(super) fn workspace(&self, profile: &str, counts: bool) -> anyhow::Result<(Access, Value)> {
        let mut told = self.ask(Question::Workspace { profile, counts })?;
        Ok((access(&told, None)?, told["used"].take()))
    }

    /// The account's workspace to change, for this one request alone.
    fn hold(&self, profile: &str) -> anyhow::Result<Access> {
        let Ok(kept) = self.life.line.edit(profile) else {
            return Ok(Access::Refused(BUSY));
        };
        let told = self.ask(Question::Workspace {
            profile,
            counts: false,
        })?;
        access(&told, Some(kept))
    }

    /// Notes that the account changed its files on the page.
    fn edited(&self, asked: &Asked<'_>, profile: &str) {
        if !asked.is_from_computer() {
            self.access.did(profile, EDITED);
        }
    }

    /// Counts what is read or written, and the answer when that is too much for this hour.
    pub(super) fn meter(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        way: Way,
        bytes: i64,
        counts: bool,
    ) -> anyhow::Result<Option<Said>> {
        self.meter_of(asked.channel(), profile, way, bytes, counts)
    }

    pub(super) fn meter_of(
        &self,
        channel: &str,
        profile: &str,
        way: Way,
        bytes: i64,
        counts: bool,
    ) -> anyhow::Result<Option<Said>> {
        let is_owner = || self.access.is_owner(profile);
        let over = self
            .usage
            .transfer(profile, way, bytes, counts.then_some(channel), is_owner)?;
        Ok(over.map(|(words, resets)| {
            let limit = match way {
                Way::Up => "upload",
                Way::Down => "download",
            };
            let mut body = json!({"error": words, "limit": limit});
            let mut extra = Vec::new();
            if let Some(resets) = resets {
                body["resets_at"] = resets.into();
                extra.push(retry_after(resets));
            }
            Said {
                extra,
                ..Said::json(StatusCode::TOO_MANY_REQUESTS, &body)
            }
        }))
    }

    /// A folder's files, or the start of one file.
    pub(super) fn files(&self, asked: &Asked<'_>, profile: &str, lists: bool) -> Answer {
        self.files_with(asked, profile, lists, None)
    }

    pub(super) fn files_with(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        lists: bool,
        beside: Option<Beside>,
    ) -> Answer {
        if !self.has_workspaces()? {
            return Ok(shown(asked, no(UNAVAILABLE)));
        }
        let query = Query::read(&asked.call.query, MOST_FIELDS);
        let fields = query
            .as_ref()
            .and_then(|query| Some((field(query, "path")?, field(query, "totals")?)));
        let Some((path, totals)) = fields else {
            return Ok(shown(asked, no(UNREADABLE)));
        };
        // Only the page asks for the sizes of folders.
        let totals = if asked.is_from_computer() { "" } else { totals };
        let (access, used) = self.workspace(profile, lists && totals != "1")?;
        let root = match access {
            Access::Folder(root, _) => root,
            Access::Refused(why) => return Ok(shown(asked, no(why))),
        };
        let read = match (lists, totals) {
            (true, "1") => workspace::totals(&root, path)
                .map(|totals| Map::from_iter([("folders".to_owned(), totals.into())])),
            (true, _) => workspace::list(&root, path).map(|mut list| {
                list.insert("used".to_owned(), used);
                list.insert("size".to_owned(), WORKSPACE.into());
                if asked.is_from_computer() && path.starts_with("artifacts") {
                    gateway::name_kinds(&root, &mut list);
                }
                list
            }),
            (false, _) => {
                let read = self.read_from(asked, profile, &root, path, LARGEST_PREVIEW, beside)?;
                return Ok(changed(asked, read));
            }
        };
        let mut read = match read {
            Ok(read) => read,
            Err(_) => return Ok(shown(asked, no(UNREADABLE))),
        };
        read.insert("versions".to_owned(), json!([1, 2]));
        Ok(Said::json(StatusCode::OK, &read.into()))
    }

    /// At most `limit` bytes of a file, once they are counted.
    pub(super) fn read_file(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        path: &str,
        limit: usize,
    ) -> Changed {
        match self.workspace(profile, false)?.0 {
            Access::Folder(root, _) => self.read_from(asked, profile, &root, path, limit, None),
            Access::Refused(why) => Ok(Err(no(why))),
        }
    }

    fn read_from(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        root: &Inside,
        path: &str,
        limit: usize,
        beside: Option<Beside>,
    ) -> Changed {
        let mut read = match workspace::preview(root, path, limit) {
            Ok(read) => read,
            Err(_) => return Ok(Err(no(UNREADABLE))),
        };
        let bytes = read["content"].as_str().map_or(0, str::len);
        let count = |bytes: usize, counts: bool| {
            let bytes = i64::try_from(bytes).unwrap_or(i64::MAX);
            self.meter(asked, profile, Way::Down, bytes, counts)
        };
        let more = match beside {
            Some((name, beside)) => {
                if let Some(refused) = count(bytes, false)? {
                    return Ok(Err(refused));
                }
                beside(root, &read).map(|part| (name, part))
            }
            None => None,
        };
        let with = more.as_ref().map_or(0, |(_, part)| part.to_string().len());
        let is_whole = read["truncated"] == json!(false) && read["binary"] == json!(false);
        read.insert("complete".to_owned(), is_whole.into());
        if let Some(refused) = count(bytes + with, true)? {
            return Ok(Err(refused));
        }
        read.insert("versions".to_owned(), json!([1, 2]));
        read.extend(more.map(|(name, part)| (name.to_owned(), part)));
        if asked.is_from_computer() && read.contains_key("revision") {
            read.insert("conditional_delete".to_owned(), true.into());
        }
        Ok(Ok(read))
    }

    /// Makes one change to the account's workspace. The words `bytes` counts are its upload.
    pub(super) fn change_files(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        bytes: usize,
        words: &Words,
        must_be_whole: Option<(&str, usize)>,
        change: impl FnOnce(&Inside) -> workspace::Done<Map<String, Value>>,
    ) -> Changed {
        let access = self.hold(profile)?;
        let bytes = i64::try_from(bytes).unwrap_or(i64::MAX);
        if let Some(refused) = self.meter(asked, profile, Way::Up, bytes, true)? {
            return Ok(Err(refused));
        }
        let (root, _held) = match access {
            Access::Folder(root, held) => (root, held),
            Access::Refused(why) => return Ok(Err(no(why))),
        };
        if let Some((path, limit)) = must_be_whole {
            match workspace::preview(&root, path, limit) {
                Ok(read) if read["binary"] == json!(true) || read["truncated"] == json!(true) => {
                    return Ok(Err(incomplete()));
                }
                Ok(_) => {}
                Err(wrong) => return Ok(Err(words.of(&wrong))),
            }
        }
        match change(&root) {
            Ok(done) => Ok(Ok(done)),
            Err(wrong) => Ok(Err(words.of(&wrong))),
        }
    }

    /// Keeps edited text of at most `limit` bytes.
    pub(super) fn save_text(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        words: &Words,
        limit: usize,
    ) -> Changed {
        if let Err(said) = contract(&asked.body, false) {
            return Ok(Err(said));
        }
        let has_workspaces = self.has_workspaces()?;
        let fields = (|| {
            Some((
                asked.words("path")?,
                asked.words("content")?,
                asked.words("revision")?,
            ))
        })();
        match fields {
            _ if !has_workspaces => Ok(Err(no(UNAVAILABLE))),
            None => Ok(Err(no((400, text("save"))))),
            Some((path, text, revision)) => self.change_files(
                asked,
                profile,
                text.len(),
                words,
                Some((path, limit)),
                |root| change::save(root, path, text, revision, limit),
            ),
        }
    }

    /// Deletes a file, or a folder with all in it when that is `recursive`. `None` says that the
    /// request does not tell.
    pub(super) fn delete_path(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        recursive: Option<bool>,
    ) -> Changed {
        if !self.has_workspaces()? {
            return Ok(Err(no(UNAVAILABLE)));
        }
        let is_second = match contract(&asked.body, false) {
            Ok(is_second) => is_second,
            Err(said) => return Ok(Err(said)),
        };
        let revision = asked.words("revision");
        if asked.wanted.path == gateway::DELETE_IF_CURRENT && revision.is_none() {
            return Ok(Err(no((400, text("revision_missing")))));
        }
        let (Some(path), Some(recursive)) = (asked.words("path"), recursive) else {
            return Ok(Err(no((400, text("delete")))));
        };
        let whole: String = path.nfc().collect();
        let whole = is_second.then_some((whole.as_str(), LARGEST_PREVIEW));
        self.change_files(asked, profile, 0, &DELETING, whole, |root| {
            change::delete(root, path, recursive, revision)
        })
    }

    pub(super) fn save_file(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        self.edited(asked, profile);
        let done = self.save_text(asked, profile, &SAVING, LARGEST_PREVIEW)?;
        Ok(changed(asked, done))
    }

    /// Why a change is refused whatever it brings, `None` when that is still to be seen. For content
    /// that takes work to make: `create_file` and `update_file` look at it all again.
    pub(super) fn refused_early(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        creates: bool,
    ) -> anyhow::Result<Option<Said>> {
        match contract(&asked.body, creates) {
            Ok(_) => self.meter(asked, profile, Way::Up, 1, false),
            Err(said) => Ok(Some(said)),
        }
    }

    pub(super) fn create_file(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        self.edited(asked, profile);
        if !self.has_workspaces()? {
            return Ok(shown(asked, no(UNAVAILABLE)));
        }
        if let Err(said) = contract(&asked.body, true) {
            return Ok(shown(asked, said));
        }
        let fields = (|| {
            Some((
                asked.words("path")?,
                flag(&asked.body, "overwrite")?,
                content(&asked.body)?,
            ))
        })();
        let Some((path, overwrite, content)) = fields else {
            return Ok(shown(asked, no(NO_SUCH_CONTENT)));
        };
        if content.len() > LARGEST_FILE {
            return Ok(shown(asked, no(TOO_LARGE)));
        }
        let checked = match self.checked(&waiting::name(path), &content, asked.request) {
            Ok(checked) => checked,
            Err(refused) => return Ok(shown(asked, refused)),
        };
        let mut done =
            self.change_files(asked, profile, content.len(), &CREATING, None, |root| {
                change::create(root, path, checked.bytes(&content), overwrite)
            })?;
        if let Ok(done) = &mut done {
            checked.says(done);
        }
        Ok(changed(asked, done))
    }

    /// Puts new content in place of a file, as computers do it.
    pub(super) fn update_file(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        if !self.has_workspaces()? {
            return Ok(shown(asked, no(UNAVAILABLE)));
        }
        let is_second = match contract(&asked.body, false) {
            Ok(is_second) => is_second,
            Err(said) => return Ok(shown(asked, said)),
        };
        let (Some(path), Some(content)) = (asked.words("path"), content(&asked.body)) else {
            return Ok(shown(asked, no(NO_SUCH_CONTENT)));
        };
        if content.len() > LARGEST_FILE {
            return Ok(shown(asked, no(TOO_LARGE)));
        }
        let whole: String = path.nfc().collect();
        let whole = is_second.then_some((whole.as_str(), LARGEST_PREVIEW));
        let checked = match self.checked(&waiting::name(path), &content, asked.request) {
            Ok(checked) => checked,
            Err(refused) => return Ok(shown(asked, refused)),
        };
        let bytes = content.len();
        let mut done = self.change_files(asked, profile, bytes, &UPDATING, whole, |root| {
            change::update(root, path, checked.bytes(&content), asked.words("revision"))
        })?;
        if let Ok(done) = &mut done {
            checked.says(done);
        }
        Ok(changed(asked, done))
    }

    pub(super) fn delete_file(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        self.edited(asked, profile);
        let done = self.delete_path(asked, profile, flag(&asked.body, "recursive"))?;
        Ok(changed(asked, done))
    }

    pub(super) fn rename_file(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        self.edited(asked, profile);
        let has_workspaces = self.has_workspaces()?;
        let fields = (|| {
            Some((
                asked.words("path")?,
                asked.words("name")?,
                asked.words("revision")?,
            ))
        })();
        let done = match fields {
            _ if !has_workspaces => Err(no(UNAVAILABLE)),
            None => Err(no((400, text("rename")))),
            Some((path, name, revision)) => {
                self.change_files(asked, profile, 0, &RENAMING, None, |root| {
                    let path = change::rename(root, path, name, revision)?;
                    Ok(Map::from_iter([("path".to_owned(), path.into())]))
                })?
            }
        };
        Ok(changed(asked, done))
    }

    /// One file, or a folder as a zip. What is read for it is counted before the first byte, so
    /// that a download which starts can end. `check=1` only asks.
    pub(super) fn download(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        if asked.call.is_from_elsewhere && !asked.is_from_computer() {
            // Another site could point a signed-in browser here and spend the hour's allowance.
            return Ok(shown(asked, no((403, text("download_elsewhere")))));
        }
        if !self.has_workspaces()? {
            return Ok(shown(asked, no(UNAVAILABLE)));
        }
        let query = Query::read(&asked.call.query, MOST_FIELDS);
        let fields = query.as_ref().and_then(|query| {
            let (path, format) = (field(query, "path")?, field(query, "format")?);
            Some((path, format, field(query, "check")?))
        });
        let Some((path, format, check)) = fields else {
            return Ok(shown(asked, no(DOWNLOADING.value)));
        };
        if !matches!(format, "" | "raw" | "zip") {
            return Ok(shown(asked, no((400, text("download_format")))));
        }
        let root = match self.workspace(profile, false)?.0 {
            Access::Folder(root, _) => root,
            Access::Refused(why) => return Ok(shown(asked, no(why))),
        };
        let is_zip = format == "zip";
        if is_zip && asked.is_from_computer() {
            // Nobody looks into the folder, and there a program would lie outside every sandbox.
            return Ok(shown(asked, no((400, text("download_format")))));
        }
        let busy = || shown(asked, no((429, text("download_busy"))));
        let found = if is_zip {
            let Some(_walking) = self.walks.begin(profile, PATIENCE) else {
                return Ok(busy());
            };
            download::folder(root, path)
        } else {
            download::file(root, path)
        };
        let found = match found {
            Ok(found) => found,
            Err(wrong) => return Ok(shown(asked, DOWNLOADING.of(&wrong))),
        };
        let warns = match self.warns(asked, &found, is_zip, check == "1") {
            Ok(warns) => warns,
            Err(refused) => return Ok(shown(asked, refused)),
        };
        let mut place = None;
        if found.size > LARGE_BYTES || found.files > LARGE_FILES || found.names > LARGE_NAMES {
            place = self.large.begin(profile, Duration::ZERO);
            if place.is_none() {
                return Ok(busy());
            }
        }
        // Each has a thread for as long as its reader takes, and there are as many as connections.
        let Ok(thread) = Arc::clone(&self.downloads).try_acquire_owned() else {
            return Ok(busy());
        };
        let asks = check == "1";
        if let Some(refused) = self.meter(asked, profile, Way::Down, found.size, !asks)? {
            return Ok(shown(asked, refused));
        }
        if asks {
            let mut counted = json!({"files": found.files, "bytes": found.size});
            if let Some(warns) = warns {
                counted["warning"] = warns.into();
            }
            return Ok(Said::json(StatusCode::OK, &counted));
        }
        Ok(sent(found, is_zip, (place, thread)))
    }
}

impl Api {
    /// A file that is no plain text is looked at before it leaves. A computer gets no program: there
    /// it would lie outside every sandbox. Who asks for one on the page is told so, and may have it.
    fn warns(
        &self,
        asked: &Asked<'_>,
        found: &Download,
        is_zip: bool,
        is_asked: bool,
    ) -> Result<Option<String>, Said> {
        if is_zip || !(is_asked || asked.is_from_computer()) {
            return Ok(None);
        }
        let looked = found.opened().map_err(|wrong| DOWNLOADING.of(&wrong))?;
        match looked::look(&found.name, looked) {
            Ok(Looked::Refused(why)) if asked.is_from_computer() => {
                Err(Said::error(StatusCode::UNSUPPORTED_MEDIA_TYPE, &why))
            }
            Ok(Looked::Refused(_)) => {
                let words = jarvis_contracts::TEXTS.at("kinds").at("warning").words();
                Ok(Some(words.replace("{name}", &found.name)))
            }
            Ok(_) => Ok(None),
            Err(error) => {
                super::upload::unchecked(asked.request, &error);
                if asked.is_from_computer() {
                    Err(no(NOT_CHECKED))
                } else {
                    Ok(None)
                }
            }
        }
    }
}

/// When to ask again for a transfer that is too much for the hour that ends at `resets`.
pub(super) fn retry_after(resets: f64) -> (&'static str, String) {
    let wait = (resets - clock()).ceil().max(1.0);
    ("Retry-After", format!("{wait}"))
}

/// Where a workspace is, as the Python server says it.
fn access(told: &Value, kept: Option<Editing>) -> anyhow::Result<Access> {
    Ok(match (told["folder"].as_str(), told["why"].as_str()) {
        (Some(folder), _) => Access::Folder(Inside::root(Path::new(folder))?, kept),
        (None, Some("none")) => Access::Refused(UNAVAILABLE),
        (None, Some("not-mounted")) => Access::Refused(NOT_MOUNTED),
        _ => anyhow::bail!("the Python server did not say where a workspace is"),
    })
}

pub(super) fn changed(asked: &Asked<'_>, done: Result<Map<String, Value>, Said>) -> Said {
    match done {
        Ok(done) => Said::json(StatusCode::OK, &done.into()),
        Err(refused) => shown(asked, refused),
    }
}

/// What a browser gets that asked for a page of its own: a refusal must not take the place of the
/// page, and with it what is being written there.
pub(super) fn shown(asked: &Asked<'_>, said: Said) -> Said {
    shown_to(asked.call, said)
}

pub(super) fn shown_to(call: &Call, said: Said) -> Said {
    if call.navigates && said.status != StatusCode::OK {
        Said::empty(StatusCode::NO_CONTENT, Vec::new())
    } else {
        said
    }
}

/// The header that names a file to save, whatever script its name is in.
pub(super) fn attachment(name: &str) -> (&'static str, String) {
    let plain: String = name
        .chars()
        .map(|letter| if letter.is_ascii() { letter } else { '_' })
        .collect();
    let mut quoted = String::new();
    for byte in name.bytes() {
        if byte.is_ascii() {
            quoted.push(char::from(byte));
        } else {
            quoted.push_str(&format!("%{byte:02X}"));
        }
    }
    let both = format!("attachment; filename=\"{plain}\"; filename*=UTF-8''{quoted}");
    ("Content-Disposition", both)
}

/// Begins to send a download, read on a thread of its own as fast as the client takes it.
fn sent(found: Download, is_zip: bool, places: (Option<Walking>, OwnedSemaphorePermit)) -> Said {
    static ODD: LazyLock<Option<Regex>> = LazyLock::new(|| Regex::new(r"[^\p{L}\p{N}._-]").ok());
    let name = ODD.as_ref().map_or_else(String::new, |odd| {
        odd.replace_all(&found.name, "_").into_owned()
    });
    let name = match name.trim_matches(['.', '_']) {
        "" if is_zip => "workspace.zip",
        "" => "file",
        name => name,
    };
    let size = (!is_zip).then(|| found.size.try_into().unwrap_or_default());
    let (pieces, taken) = mpsc::channel(1);
    spawn_blocking(move || {
        let _places = places;
        let mut out = Pieces {
            held: Vec::new(),
            pieces,
        };
        // Without its last word the reply is cut short: the file changed, or the reader left.
        if found.send(&mut out).is_ok() && out.give().is_ok() {
            let _ = out.pieces.blocking_send(Bytes::new());
        }
    });
    Said {
        status: StatusCode::OK,
        kind: if is_zip {
            "application/zip"
        } else {
            "application/octet-stream"
        }
        .to_owned(),
        body: Content::Pieces(
            super::Pieces {
                size,
                taken,
                until: None,
            }
            .into(),
        ),
        extra: vec![attachment(name)],
        sign_in: None,
    }
}

/// Gathers small writes, and waits until the client has room.
struct Pieces {
    held: Vec<u8>,
    pieces: mpsc::Sender<Bytes>,
}

impl Pieces {
    fn give(&mut self) -> std::io::Result<()> {
        if self.held.is_empty() {
            return Ok(());
        }
        let piece = std::mem::take(&mut self.held).into();
        let sent = self.pieces.blocking_send(piece);
        sent.map_err(|_| std::io::ErrorKind::BrokenPipe.into())
    }
}

impl std::io::Write for &mut Pieces {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.held.extend_from_slice(bytes);
        if self.held.len() >= PIECE / 4 {
            self.give()?;
        }
        Ok(bytes.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}
