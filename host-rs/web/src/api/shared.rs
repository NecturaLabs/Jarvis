//! Artifacts as visitors see them: whoever has the link of a public one, and the people one is shared
//! with, who may sign in for that alone. What they read counts for its owner.

use http::StatusCode;
use jarvis_contracts::artifacts::{LARGEST, kind};
use serde_json::{Value, json};

use super::{
    AfterChange as _, Answer, Api, Asked, Content, Halt, POLICY, Said,
    artifacts::text,
    files::{Access, UNAVAILABLE, no, shown},
    sign_in::redirect,
};
use crate::{
    link::Provider,
    pages,
    query::Query,
    store::{
        access::{Identity, Verified},
        artifacts::{Mode, Share, VIEWER_SECONDS, Viewer},
        usage::Way,
    },
    workspace::download,
};

const COOKIE: &str = "jarvis-viewer";
/// Marks a sign-in only to see a shared page, with the ID of the artifact after it.
pub(super) const MARK: &str = "viewer:";
pub(super) const PAGE: &str = "/a/";
pub(super) const HTML: &str = "text/html; charset=utf-8";
pub const SIGN_OUT: &str = "/artifact-auth/logout";
pub(super) const MOST_FIELDS: usize = 4;
pub(super) const NOT_FOUND: (u16, &str) = (404, text("not_found"));

/// Whether `path` is the page of an artifact.
pub fn is_page(path: &str) -> bool {
    let id = path.strip_prefix(PAGE);
    id.is_some_and(|id| !id.is_empty() && !id.contains('/'))
}

/// A refusal as a page of its own: its words alone.
pub(super) fn plainly(said: Said) -> Said {
    let words = match &said.body {
        Content::Whole(body) => serde_json::from_slice(body).unwrap_or(Value::Null),
        Content::Pieces { .. } => Value::Null,
    };
    let words = words["error"].as_str().unwrap_or(text("gone")).to_owned();
    Said {
        kind: "text/plain; charset=utf-8".to_owned(),
        body: words.into(),
        ..said
    }
}

pub(super) fn page(status: StatusCode, words: String) -> Said {
    Said {
        status,
        kind: HTML.to_owned(),
        body: words.into(),
        extra: Vec::new(),
        sign_in: None,
    }
}

/// Whoever asks: an account of this site, and a visitor who signed in for shared pages.
type Visitor = (Option<Identity>, Option<Viewer>);

/// What `content` counts when it is sent. A page is built anew from what its file holds, so it can
/// be larger than that: then this counts, not the file.
pub(super) fn sent(content: &str) -> i64 {
    i64::try_from(content.len()).unwrap_or(i64::MAX)
}

impl Api {
    pub(super) fn visitor(&self, asked: &Asked<'_>) -> anyhow::Result<Visitor> {
        let user = self.identity(asked)?;
        Ok((user, self.artifacts.viewer(asked.cookie(COOKIE))?))
    }

    /// What is shared under an ID, unless its owner may not use the site any more.
    pub(super) fn shared(&self, id: &str) -> anyhow::Result<Option<Share>> {
        let Some(share) = self.artifacts.by_id(id)? else {
            return Ok(None);
        };
        let shows =
            self.access.approved(&share.profile)? || self.access.is_owner(&share.profile)?;
        Ok(shows.then_some(share))
    }

    /// Whether the file of `share` surely is what was approved, by its time alone.
    fn is_as_approved(&self, share: &Share) -> anyhow::Result<bool> {
        if !self.has_workspaces()? {
            return Ok(false);
        }
        let Access::Folder(root, _) = self.workspace(&share.profile, false)?.0 else {
            return Ok(false);
        };
        let changed = download::changed(&root, &share.path);
        Ok(changed.is_ok_and(|changed| share.is_since(changed)))
    }

    /// What an artifact is that the visitor may see, and its text. Its bytes count as its owner's
    /// download, but not `for_frame`: then those of its document count.
    pub(super) fn seen(
        &self,
        asked: &Asked<'_>,
        share: &Share,
        for_frame: bool,
    ) -> Result<Result<(&'static str, String), Said>, Halt> {
        if !self.has_workspaces()? {
            return Ok(Err(no(UNAVAILABLE)));
        }
        let root = match self.workspace(&share.profile, false)?.0 {
            Access::Folder(root, _) => root,
            Access::Refused(why) => return Ok(Err(no(why))),
        };
        let Ok(content) = download::whole(&root, &share.path, LARGEST, None) else {
            return Ok(Err(no(NOT_FOUND)));
        };
        if share.mode != Mode::Private && !self.artifacts.is_approved(share, &content)? {
            return Ok(Err(no(NOT_FOUND)));
        }
        let bytes = i64::try_from(content.len()).unwrap_or(i64::MAX);
        let Ok(content) = String::from_utf8(content) else {
            return Ok(Err(no((415, text("no_text")))));
        };
        if kind(&share.path) == "html"
            && let Some(refused) = self.meter(asked, &share.profile, Way::Down, bytes, false)?
        {
            return Ok(Err(refused)); // before its page is built
        }
        let (kind, content) = self.as_shown(&root, &share.path, content)?;
        let bytes = bytes.max(sent(&content));
        if for_frame && kind == "html" {
            return Ok(Ok((kind, content)));
        }
        if let Some(refused) = self.meter(asked, &share.profile, Way::Down, bytes, true)? {
            return Ok(Err(refused));
        }
        Ok(Ok((kind, content)))
    }

    pub(super) fn is_open(&self, share: &Share, (user, viewer): &Visitor) -> anyhow::Result<bool> {
        let account = user.as_ref().map_or("", |user| &user.profile);
        let discord = user.as_ref().filter(|user| user.provider() == "discord");
        let discord = discord.map_or("", |user| {
            let principal = user.principal.as_str();
            principal.strip_prefix("discord:").unwrap_or(principal)
        });
        if share.is_open_to(account, discord, viewer.as_ref()) {
            return Ok(true);
        }
        let Some(user) = user.as_ref().filter(|_| share.mode == Mode::Whitelist) else {
            return Ok(false);
        };
        let google = share.list.iter().filter(|(known, _)| known == "google");
        let addresses = google.map(|(_, address)| address);
        self.access.signs_in_as(&user.principal, addresses)
    }

    /// `/a/<id>`
    pub(super) fn shared_page(&self, asked: &Asked<'_>) -> Answer {
        let visitor = self.visitor(asked)?;
        let id = asked.wanted.path.strip_prefix(PAGE).unwrap_or_default();
        let Some(share) = self.shared(id)? else {
            return Ok(plainly(no(NOT_FOUND)));
        };
        if !self.is_open(&share, &visitor)? {
            if share.mode != Mode::Whitelist {
                return Ok(plainly(no(NOT_FOUND)));
            }
            let (google, discord) = (self.google.is_some(), self.discord.is_some());
            let gate = pages::gate(&share, google, discord, visitor.1.as_ref());
            return Ok(page(StatusCode::FORBIDDEN, gate));
        }
        let for_frame = self.is_as_approved(&share)?;
        let (kind, content) = match self.seen(asked, &share, for_frame)? {
            Ok(found) => found,
            Err(refused) => return Ok(plainly(refused)),
        };
        let is_framed = kind == "html";
        let viewer = visitor.1.filter(|_| visitor.0.is_none());
        let mut said = page(
            StatusCode::OK,
            pages::artifact(&share, kind, &content, viewer.as_ref()),
        );
        if is_framed {
            let (origin, address) = (&asked.call.origin, pages::document(&share));
            let policy = format!("{}; frame-src {origin}{address}", self.policy);
            said.extra.push((POLICY, policy));
        }
        Ok(said)
    }

    /// `/api/shared/artifact?id=<id>`
    pub(super) fn shared_artifact(&self, asked: &Asked<'_>) -> Answer {
        let visitor = self.visitor(asked)?;
        let query = Query::read(&asked.call.query, MOST_FIELDS);
        let id = query.as_ref().and_then(|query| query.only("id"));
        let Some(share) = self.shared(id.unwrap_or_default())? else {
            return Ok(shown(asked, no(NOT_FOUND)));
        };
        if !self.is_open(&share, &visitor)? {
            if share.mode != Mode::Whitelist {
                return Ok(shown(asked, no(NOT_FOUND)));
            }
            let sign_in = json!({
                "error": text("sign_in"),
                "signin": true,
                "google": self.google.is_some(),
                "discord": self.discord.is_some(),
                "artifact": share.id,
            });
            return Ok(shown(asked, Said::json(StatusCode::FORBIDDEN, &sign_in)));
        }
        let (kind, content) = match self.seen(asked, &share, false)? {
            Ok(found) => found,
            Err(refused) => return Ok(shown(asked, refused)),
        };
        let artifact = json!({
            "id": share.id,
            "title": share.name(),
            "path": share.path,
            "kind": kind,
            "content": content,
            "read_only": true,
        });
        Ok(Said::json(StatusCode::OK, &artifact))
    }

    /// The artifact in a query that is shared with people, who may sign in for it.
    fn listed(&self, asked: &Asked<'_>) -> anyhow::Result<Option<Share>> {
        let query = Query::read(&asked.call.query, MOST_FIELDS);
        let id = query.as_ref().and_then(|query| query.only("artifact"));
        let share = self.shared(id.unwrap_or_default())?;
        Ok(share.filter(|share| share.mode == Mode::Whitelist))
    }

    pub(super) fn view_start(&self, asked: &Asked<'_>, provider: Option<&Provider>) -> Answer {
        let (Some(share), Some(provider)) = (self.listed(asked)?, provider) else {
            return Ok(Said::error(StatusCode::NOT_FOUND, super::sign_in::GONE));
        };
        let (to, cookie) = self.begin(asked, provider, &format!("{MARK}{}", share.id))?;
        Ok(redirect(to, vec![cookie]))
    }

    /// Ends a sign-in that was begun to see an artifact: no account is opened or looked for.
    pub(super) fn view(
        &self,
        asked: &Asked<'_>,
        user: &Verified,
        artifact: &str,
        expired: (&'static str, String),
    ) -> Answer {
        let before = self.artifacts.close_viewer(asked.cookie(COOKIE));
        let token = before.and_then(|()| self.artifacts.grant(user));
        let cookie = asked.set_cookie(COOKIE, &token.after_change()?, VIEWER_SECONDS);
        Ok(redirect(format!("{PAGE}{artifact}"), vec![expired, cookie]))
    }

    pub(super) fn view_end(&self, asked: &Asked<'_>) -> Answer {
        let share = self.listed(asked)?;
        self.artifacts.close_viewer(asked.cookie(COOKIE))?;
        let to = share.map_or_else(|| "/".to_owned(), |share| format!("{PAGE}{}", share.id));
        Ok(redirect(to, vec![asked.set_cookie(COOKIE, "", 0)]))
    }
}
