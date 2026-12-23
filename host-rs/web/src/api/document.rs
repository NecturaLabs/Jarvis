//! HTML artifacts as documents of their own, which a page shows in a frame: `webchat/artifact_document.py`
//! in Rust.
//!
//! An account's document may hold anything. Its header lets only the scripts of Jarvis's own reports
//! run, and nothing is loaded from elsewhere. Opened outside a frame, no script runs at all. Elements
//! that a browser asks others for whatever the header says are taken out.

use std::sync::LazyLock;

use http::StatusCode;
use jarvis_contracts::artifacts::{LARGEST, is_path, kind};
use regex_lite::Regex;

use super::{
    Answer, Api, Asked, Halt, POLICY, Said,
    artifacts::text,
    files::{Access, UNAVAILABLE, UNREADABLE, no},
    shared::{MOST_FIELDS, NOT_FOUND, PAGE, page, plainly, sent},
};
use crate::{
    pages,
    query::Query,
    store::{access::Identity, usage::Way},
    workspace::{Wrong, download},
};

const DOCUMENT: &str = "/document";
const DNS_PREFETCH: &str = "X-DNS-Prefetch-Control";

/// The artifact whose document is at `path`.
fn artifact(path: &str) -> Option<&str> {
    let id = path.strip_prefix(PAGE)?.strip_suffix(DOCUMENT)?;
    (!id.is_empty() && !id.contains('/')).then_some(id)
}

/// Whether `path` is the document of a shared artifact.
pub fn is_document(path: &str) -> bool {
    artifact(path).is_some()
}

/// The tags of a closed kind that do nothing of that sort.
static OPEN: LazyLock<Option<Regex>> = LazyLock::new(|| {
    let forms = pages::rules("open").join("|");
    Regex::new(&format!("^(?:{forms})")).ok()
});

/// `document` as it is sent: nothing in it makes a browser turn to others at once. No policy stops
/// `<link rel=preconnect>`, and a frame inside could hold one written in entities. A refresh is
/// stopped only after its host was looked up. Such a tag is sent as a comment.
fn closed(document: &str) -> String {
    let is_kind = |rest: &str, kind: &String| {
        let name = rest.as_bytes().get(..kind.len());
        name.is_some_and(|name| name.eq_ignore_ascii_case(kind.as_bytes()))
    };
    let is_open = |rest: &str| OPEN.as_ref().is_some_and(|open| open.is_match(rest));
    let mut parts = document.split('<');
    let mut sent = parts.next().unwrap_or_default().to_owned();
    for rest in parts {
        sent.push('<');
        if pages::rules("closed")
            .iter()
            .any(|kind| is_kind(rest, kind))
            && !is_open(rest)
        {
            sent.push('!');
        }
        sent.push_str(rest);
    }
    sent
}

/// `said` with the headers of a document that only this site, or its page elsewhere, may frame.
///
/// They hold two policies, and a script has to pass both: a hash alone also lets a script from
/// anywhere run that names it in `integrity`, and its address is asked for before it is checked.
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
    let inline = pages::rules("inline").iter();
    let policies = inline.fold(rules.join("; "), |all, one| all + ", " + one);
    said.extra.push((POLICY, policies));
    said.extra.push((DNS_PREFETCH, "off".to_owned()));
    said
}

impl Api {
    /// `/a/<id>/document`
    pub(super) fn shared_document(&self, asked: &Asked<'_>) -> Answer {
        let visitor = self.visitor(asked)?;
        let share = self.shared(artifact(&asked.wanted.path).unwrap_or_default())?;
        let content = match share.filter(|share| kind(&share.path) == "html") {
            Some(share) if self.is_open(&share, &visitor)? => self.seen(asked, &share, false)?,
            _ => Err(no(NOT_FOUND)),
        };
        let said = match content {
            Ok(("html", words)) => page(StatusCode::OK, closed(&words)),
            Ok(_) => plainly(no(NOT_FOUND)),
            Err(refused) => plainly(refused),
        };
        Ok(sealed(asked, said, ""))
    }

    /// `/api/artifact/preview?path=<path>&revision=<revision>`
    pub(super) fn preview(&self, asked: &Asked<'_>, user: &Identity) -> Answer {
        let said = match self.own_html(asked, user)? {
            Ok(content) => page(StatusCode::OK, closed(&content)),
            Err(refused) => plainly(refused),
        };
        Ok(sealed(asked, said, &self.page))
    }

    /// One of the account's own HTML artifacts, as it is or as the revision asked for.
    fn own_html(&self, asked: &Asked<'_>, user: &Identity) -> Result<Result<String, Said>, Halt> {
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
            Ok(content) => String::from_utf8(content),
            Err(Wrong::Stale) => return Ok(Err(no((409, text("changed"))))),
            Err(_) => return Ok(Err(no(UNREADABLE))),
        };
        let Ok(content) = content else {
            return Ok(Err(no((415, text("no_text")))));
        };
        let bytes = sent(&content);
        if let Some(refused) = self.meter(asked, &user.profile, Way::Down, bytes, false)? {
            return Ok(Err(refused)); // before the page is built
        }
        let ("html", content) = self.as_shown(&root, path, content)? else {
            return Ok(Err(no((404, text("none")))));
        };
        let bytes = bytes.max(sent(&content));
        let refused = self.meter(asked, &user.profile, Way::Down, bytes, true)?;
        Ok(refused.map_or(Ok(content), Err))
    }
}
