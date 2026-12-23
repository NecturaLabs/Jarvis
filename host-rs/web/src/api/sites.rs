//! The sites an account hosts: what its owner sees and changes, and what everyone else is shown
//! (ADR 0061). `webchat/site_api.py` in Rust, but for what makes a release.

use std::{path::PathBuf, sync::Arc, time::Duration};

use bytes::Bytes;
use http::StatusCode;
use percent_encoding::{AsciiSet, NON_ALPHANUMERIC, percent_decode_str, utf8_percent_encode};
use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::{AfterChange as _, Answer, Api, Asked, Halt, POLICY, Said, files};
use crate::{
    store::{
        Db,
        sites::{Action, Change, HOURS, Refused, Showing, Site, Sites, TEXTS},
        usage::Way,
    },
    words::strip,
};

const VISIBILITY: [&str; 2] = jarvis_contracts::CHOICES.at("site_visibility").names();
/// Where hosted pages are.
pub const PREFIX: &str = "/sites/";
const SITE: jarvis_contracts::Json = jarvis_contracts::LIMITS.at("site");
const LONGEST_TITLE: usize = SITE.at("title_characters").whole();
const LEAST_HOURS: f64 = SITE.at("hours_min").number();
const MOST_HOURS: f64 = SITE.at("hours_max").number();
const PLAIN: &str = "text/plain; charset=utf-8";
const HTML: &str = "text/html; charset=utf-8";
/// What a path keeps as it is.
const KEPT: &AsciiSet = &NON_ALPHANUMERIC
    .remove(b'/')
    .remove(b'_')
    .remove(b'.')
    .remove(b'-')
    .remove(b'~');

/// What the Python server says about sites.
#[derive(Deserialize)]
pub struct Told {
    file: PathBuf,
    /// The public address of the server, without a slash at its end.
    origin: String,
    /// What a hosted page may do, with `{site}` for its own name.
    policy: String,
    /// Whether a site may be put online now.
    releases: bool,
}

pub struct Hosting {
    sites: Sites,
    told: Told,
}

impl Hosting {
    pub fn new(told: Told) -> Self {
        let db = Db::new(told.file.clone(), Duration::from_secs(10));
        Self {
            sites: Sites::new(db),
            told,
        }
    }
}

/// A file of a site while it is sent.
struct Content(Arc<Vec<u8>>);

impl AsRef<[u8]> for Content {
    fn as_ref(&self) -> &[u8] {
        &self.0
    }
}

fn words(name: &str) -> &'static str {
    TEXTS.at(name).words()
}

fn invalid(name: &str) -> Said {
    Said::error(StatusCode::BAD_REQUEST, words(name))
}

fn conflict(name: &str) -> Said {
    Said::error(StatusCode::CONFLICT, words(name))
}

fn refused(refused: &Refused) -> Said {
    let (status, words) = match refused {
        Refused::Conflict(words) => (StatusCode::CONFLICT, words),
        Refused::Invalid(words) => (StatusCode::BAD_REQUEST, words),
        Refused::TooMuch(words) => (StatusCode::TOO_MANY_REQUESTS, words),
    };
    Said::error(status, words)
}

fn is_id(words: &str) -> bool {
    (16..=48).contains(&words.len())
        && words
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
}

/// Whether a value is this number to Python, which takes true for 1.
fn is_number(value: &Value, number: i64) -> bool {
    match value {
        Value::Bool(is) => i64::from(*is) == number,
        #[expect(clippy::cast_precision_loss)]
        Value::Number(said) => said.as_f64() == Some(number as f64),
        _ => false,
    }
}

/// For how long a site is to be online, if that is said.
fn hours(body: &Map<String, Value>) -> Result<Option<f64>, Said> {
    match body.get("ttl_hours") {
        None | Some(Value::Null) => Ok(None),
        Some(said) => {
            let hours = said.as_f64();
            match hours.filter(|hours| (LEAST_HOURS..=MOST_HOURS).contains(hours)) {
                Some(hours) => Ok(Some(hours)),
                None => {
                    let words = words("hours")
                        .replace("{least}", &LEAST_HOURS.to_string())
                        .replace("{most}", &MOST_HOURS.to_string());
                    Err(Said::error(StatusCode::BAD_REQUEST, &words))
                }
            }
        }
    }
}

/// The title and the visibility a site is to have.
fn labels<'a>(site: &'a Site, body: &'a Map<String, Value>) -> Result<(String, &'a str), Said> {
    let title = match body.get("title") {
        None => site.title.clone(),
        Some(title) => match strip(title.as_str().unwrap_or_default()) {
            "" => return Err(invalid("title")),
            title => title.chars().take(LONGEST_TITLE).collect(),
        },
    };
    let visibility: &str = match body.get("visibility") {
        None => &site.visibility,
        Some(said) => match said.as_str().filter(|said| VISIBILITY.contains(said)) {
            Some(said) => said,
            None => return Err(invalid("visibility")),
        },
    };
    Ok((title, visibility))
}

/// The type of a file by the end of its name.
fn kind(path: &str) -> &'static str {
    let end = path.rsplit_once('.').map_or("", |(_, end)| end);
    match end.to_lowercase().as_str() {
        "html" | "htm" => HTML,
        "css" => "text/css; charset=utf-8",
        "js" | "mjs" => "text/javascript; charset=utf-8",
        "json" => "application/json; charset=utf-8",
        "txt" | "md" => PLAIN,
        "svg" => "image/svg+xml",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "gif" => "image/gif",
        "webp" => "image/webp",
        "avif" => "image/avif",
        "mp4" => "video/mp4",
        "webm" => "video/webm",
        "mp3" => "audio/mpeg",
        "wav" => "audio/wav",
        "ico" => "image/x-icon",
        "woff" => "font/woff",
        "woff2" => "font/woff2",
        "ttf" => "font/ttf",
        "otf" => "font/otf",
        "pdf" => "application/pdf",
        "xml" => "application/xml; charset=utf-8",
        _ => "application/octet-stream",
    }
}

/// An answer to a visitor, in words.
fn plain(status: StatusCode, words: &str) -> Said {
    Said {
        kind: PLAIN.to_owned(),
        body: Bytes::copy_from_slice(words.as_bytes()).into(),
        ..Said::empty(status, Vec::new())
    }
}

/// Sends a visitor on for good, so that links beside the page they open work.
fn moved(to: String) -> Said {
    Said {
        kind: PLAIN.to_owned(),
        ..Said::empty(StatusCode::MOVED_PERMANENTLY, vec![("Location", to)])
    }
}

impl Api {
    /// A site as its owner sees it. A computer has no page the address could belong to, so it gets
    /// the whole one.
    fn entry(&self, asked: &Asked<'_>, site: &Site, views: i64) -> Value {
        let has_expired = site.has_expired();
        let origin = if asked.is_from_computer() {
            self.hosting.told.origin.as_str()
        } else {
            ""
        };
        json!({
            "id": site.id,
            "title": site.title,
            "path": site.folder,
            "visibility": site.visibility,
            "url": format!("{origin}{PREFIX}{}/", site.id),
            "views_today": views,
            "revision": site.revision,
            "version": site.version,
            "rollback": site.previous != 0,
            "updated_at": site.updated.map_or(json!(0), |at| json!(at)),
            "live": site.version != 0 && !has_expired,
            "expired": has_expired,
            "expires_at": site.expires,
            "created_at": site.created,
        })
    }

    /// What the account may still send this hour, and when that hour ends.
    fn left_to_send(&self, profile: &str) -> anyhow::Result<(Option<i64>, Value)> {
        let mut used = self.usage.of(profile, || self.access.is_owner(profile))?;
        let mut window = used["download"].take();
        let used = window["used"].as_i64().unwrap_or_default();
        let left = window["limit"].as_i64().map(|limit| (limit - used).max(0));
        Ok((left, window["resets"].take()))
    }

    pub(super) fn sites(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let (left, resets) = self.left_to_send(profile)?;
        let sites = self.hosting.sites.of(profile)?;
        let sites: Vec<Value> = sites
            .iter()
            .map(|(site, views)| self.entry(asked, site, *views))
            .collect();
        let said = json!({"sites": sites, "download": {"remaining": left, "resets": resets}});
        Ok(Said::json(StatusCode::OK, &said))
    }

    /// The site of the account that a request names.
    fn own_site(&self, asked: &Asked<'_>, profile: &str) -> anyhow::Result<Result<Site, Said>> {
        let Some(id) = asked.words("id").filter(|id| is_id(id)) else {
            return Ok(Err(invalid("id")));
        };
        let site = self.hosting.sites.get(id)?;
        let site = site.filter(|site| site.profile == profile);
        Ok(site.ok_or_else(|| Said::error(StatusCode::NOT_FOUND, words("missing"))))
    }

    /// Changes a site's title or who may open it, or puts an earlier or expired release online.
    pub(super) fn change_site(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let body = &asked.body;
        if body.get("action").is_some_and(|action| action == "release") {
            return Err(Halt::HandOn); // the Python server builds it
        }
        let site = match self.own_site(asked, profile)? {
            Ok(site) => site,
            Err(said) => return Ok(files::shown(asked, said)),
        };
        let said = match self.changed(asked, &site, body)? {
            Ok(said) | Err(said) => said,
        };
        Ok(files::shown(asked, said))
    }

    fn changed(
        &self,
        asked: &Asked<'_>,
        site: &Site,
        body: &Map<String, Value>,
    ) -> anyhow::Result<Result<Said, Said>> {
        let (title, visibility) = match labels(site, body) {
            Ok(labels) => labels,
            Err(said) => return Ok(Err(said)),
        };
        let releases = self.hosting.told.releases;
        let is_published = visibility == "public" && !site.is_public();
        if is_published && site.has_expired() {
            return Ok(Err(invalid("expired")));
        }
        if is_published && (!releases || site.version == 0) {
            return Ok(Err(invalid("unreleased")));
        }
        let action = match body.get("action").map_or(Some("edit"), Value::as_str) {
            Some("edit") => Action::Edit,
            Some("rollback") => Action::Rollback,
            Some("resume") => Action::Resume,
            _ => return Ok(Err(invalid("action"))),
        };
        let revision = body.get("revision");
        if revision.is_some_and(|revision| !is_number(revision, site.revision)) {
            return Ok(Err(conflict("changed")));
        }
        if action != Action::Edit && (visibility != site.visibility || title != site.title) {
            return Ok(Err(invalid("apart")));
        }
        let hours = match hours(body) {
            Ok(None) if action == Action::Resume => Some(HOURS),
            Ok(hours) => hours,
            Err(said) => return Ok(Err(said)),
        };
        if action == Action::Resume && !releases {
            return Ok(Err(invalid("disabled")));
        }
        let showing = Showing {
            left: self.left_to_send(&site.profile)?.0,
            is_shown: self.may_enter(&site.profile)?,
        };
        let change = Change {
            revision: site.revision,
            action,
            title: &title,
            visibility,
            hours,
        };
        Ok(
            match self.hosting.sites.change(&site.id, &change, showing)? {
                Ok((site, views)) => {
                    let site = self.entry(asked, &site, views);
                    Ok(Said::json(StatusCode::OK, &json!({"site": site})))
                }
                Err(why) => Err(refused(&why)),
            },
        )
    }

    /// Stops hosting a site. Its folder stays in the workspace.
    pub(super) fn delete_site(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        let site = match self.own_site(asked, profile)? {
            Ok(site) => site,
            Err(said) => return Ok(files::shown(asked, said)),
        };
        let revision = asked.body.get("revision");
        let said = if revision.is_some_and(|revision| !is_number(revision, site.revision)) {
            conflict("changed_stop")
        } else {
            match self.hosting.sites.delete(&site.id, site.revision)? {
                Ok(()) => Said::json(StatusCode::OK, &json!({"deleted": true})),
                Err(why) => refused(&why),
            }
        };
        Ok(files::shown(asked, said))
    }

    /// Shows a file of a site to anyone, or to its owner alone while it is private.
    pub(super) fn hosted(&self, asked: &Asked<'_>) -> Answer {
        let visitor = self.identity(asked)?;
        let missing = || plain(StatusCode::NOT_FOUND, words("missing"));
        let sites = &self.hosting.sites;
        let path = asked.wanted.path.strip_prefix(PREFIX);
        let path = path.ok_or(Halt::HandOn)?;
        let (id, rest) = match path.split_once('/') {
            Some((id, rest)) => (id, Some(rest)),
            None => (path, None),
        };
        let site = if is_id(id) { sites.get(id)? } else { None };
        let Some(site) = site.filter(|site| site.version != 0 && !site.has_expired()) else {
            return Ok(missing());
        };
        let is_theirs = visitor.is_some_and(|visitor| visitor.profile == site.profile);
        if !(site.is_public() || is_theirs) || !self.may_enter(&site.profile)? {
            return Ok(missing());
        }
        let Some(rest) = rest else {
            return Ok(moved(format!("{PREFIX}{id}/")));
        };
        let mut path = percent_decode_str(rest).decode_utf8_lossy().into_owned();
        if path.is_empty() || path.ends_with('/') {
            path.push_str("index.html");
        }
        let Some(content) = sites.file(&site, &path)? else {
            return Ok(
                if sites.file(&site, &format!("{path}/index.html"))?.is_some() {
                    let path = utf8_percent_encode(&path, KEPT);
                    moved(format!("{PREFIX}{id}/{path}/"))
                } else {
                    plain(StatusCode::NOT_FOUND, words("no_file"))
                },
            );
        };
        let bytes = i64::try_from(content.len()).unwrap_or(i64::MAX);
        let is_owner = || self.access.is_owner(&site.profile);
        let over = self
            .usage
            .transfer(&site.profile, Way::Down, bytes, Some("web"), is_owner)?;
        if let Some((words, resets)) = over {
            let mut said = plain(StatusCode::TOO_MANY_REQUESTS, &words);
            said.extra.extend(resets.map(files::retry_after));
            return Ok(said);
        }
        let kind = kind(&path);
        if kind == HTML {
            sites.opened(id).after_change()?;
        }
        let policy = self.hosting.told.policy.replace("{site}", id);
        Ok(Said {
            kind: kind.to_owned(),
            body: Bytes::from_owner(Content(content)).into(),
            ..Said::empty(StatusCode::OK, vec![(POLICY, policy)])
        })
    }
}
