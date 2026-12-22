//! HTML artifacts as documents of their own, which a page shows in a frame: `webchat/artifact_document.py`
//! in Rust.
//!
//! An account's document may hold anything. Its header lets only the scripts of Jarvis's own reports
//! run, and nothing is loaded from elsewhere. Opened outside a frame, no script runs at all.

use http::StatusCode;
use jarvis_contracts::artifacts::{LARGEST, is_path, kind};

use super::{
    Answer, Api, Asked, Halt, POLICY, Said,
    artifacts::text,
    files::{Access, UNAVAILABLE, UNREADABLE, no},
    shared::{HTML, MOST_FIELDS, NOT_FOUND, PAGE, page, plainly},
};
use crate::{
    pages,
    query::Query,
    store::{access::Identity, usage::Way},
    workspace::{Wrong, download},
};

const DOCUMENT: &str = "/document";

/// The artifact whose document is at `path`.
fn artifact(path: &str) -> Option<&str> {
    let id = path.strip_prefix(PAGE)?.strip_suffix(DOCUMENT)?;
    (!id.is_empty() && !id.contains('/')).then_some(id)
}

/// Whether `path` is the document of a shared artifact.
pub fn is_document(path: &str) -> bool {
    artifact(path).is_some()
}

/// `said` with the header of a document that only this site, or its page elsewhere, may frame.
fn sealed(asked: &Asked<'_>, mut said: Said, page: &str) -> Said {
    let is_framed = asked.call.is_framed;
    let rights = pages::rules("rights").iter();
    let rights = rights.filter(|right| is_framed || *right != "allow-scripts");
    let mut rules = vec![rights.fold("sandbox".to_owned(), |all, right| all + " " + right)];
    rules.extend(pages::rules("policy").iter().cloned());
    rules.push(if is_framed {
        let known = pages::rules("scripts").iter();
        known.fold("script-src".to_owned(), |all, one| format!("{all} '{one}'"))
    } else {
        "script-src 'none'".to_owned()
    });
    let page = if page.is_empty() {
        String::new()
    } else {
        format!(" {page}")
    };
    rules.push(format!("frame-ancestors 'self'{page}"));
    said.extra.push((POLICY, rules.join("; ")));
    said
}

impl Api {
    /// `/a/<id>/document`
    pub(super) fn shared_document(&self, asked: &Asked<'_>) -> Answer {
        let visitor = self.visitor(asked)?;
        let share = self.shared(artifact(&asked.wanted.path).unwrap_or_default())?;
        let content = match share.filter(|share| kind(&share.path) == "html") {
            Some(share) if self.is_open(&share, &visitor)? => self.seen(asked, &share, true)?,
            _ => Err(no(NOT_FOUND)),
        };
        let said = content.map_or_else(plainly, |words| page(StatusCode::OK, words));
        Ok(sealed(asked, said, ""))
    }

    /// `/api/artifact/preview?path=<path>&revision=<revision>`
    pub(super) fn preview(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let said = self.own_html(asked, user)?;
        let said = said.map_or_else(plainly, |content| Said {
            kind: HTML.to_owned(),
            body: content.into(),
            ..Said::empty(StatusCode::OK, Vec::new())
        });
        Ok(sealed(asked, said, &self.page))
    }

    /// One of the account's own HTML artifacts, as it is or as the revision asked for.
    fn own_html(&self, asked: &Asked<'_>, user: &Identity) -> Result<Result<Vec<u8>, Said>, Halt> {
        let query = Query::read(&asked.call.query, MOST_FIELDS).unwrap_or_default();
        let path = query.only("path").filter(|path| is_path(path));
        let Some(path) = path.filter(|path| kind(path) == "html") else {
            return Ok(Err(no((404, text("none")))));
        };
        if !self.has_workspaces()? {
            return Ok(Err(no(UNAVAILABLE)));
        }
        let root = match self.workspace(&user.profile, false)?.0 {
            Access::Folder(root, _) => root,
            Access::Refused(why) => return Ok(Err(no(why))),
        };
        let content = match download::whole(&root, path, LARGEST, query.only("revision")) {
            Ok(content) if str::from_utf8(&content).is_err() => {
                return Ok(Err(no((415, text("no_text")))));
            }
            Ok(content) => content,
            Err(Wrong::Stale) => return Ok(Err(no((409, text("changed"))))),
            Err(_) => return Ok(Err(no(UNREADABLE))),
        };
        let bytes = i64::try_from(content.len()).unwrap_or(i64::MAX);
        let refused = self.meter(asked, &user.profile, Way::Down, bytes, true)?;
        Ok(refused.map_or(Ok(content), Err))
    }
}
