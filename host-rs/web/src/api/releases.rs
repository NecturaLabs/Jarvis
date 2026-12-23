//! Making a site from a folder of an account's workspace, and its later releases: the part of
//! `webchat/site_api.py` that builds.

use std::cell::RefCell;

use http::StatusCode;
use serde_json::{Map, Value, json};

use super::{Answer, Api, Asked, SIGN_IN_FIRST, Said, files, gateway, sites};
use crate::{
    release::{self, Files},
    store::{
        inside::Inside,
        sites::{Action, Asks, Change, HOURS, New, Refused, Showing, Site},
    },
    words::strip,
    workspace::{self, download::Walking},
};

/// A site that was made or changed, with how often it was opened today, or what is said instead.
pub(super) type Made = anyhow::Result<Result<(Site, i64), Said>>;

/// Who wants a change of a site: a page, a computer, or the tool of a request.
pub(super) struct Wish<'a> {
    pub(super) profile: &'a str,
    /// Why whoever asks may no longer, asked again right before the change.
    pub(super) refusal: &'a dyn Fn() -> anyhow::Result<Option<Said>>,
    /// Whether they stopped it. Nothing is changed then.
    pub(super) is_stopped: &'a dyn Fn() -> bool,
}

/// The files of a release. While it lives, its account builds no other.
struct Built<'a> {
    files: Files,
    _place: Walking<'a>,
}

fn invalid(name: &str) -> Said {
    sites::invalid(name)
}

/// The folder that a request names, or `None` when it names none that could be a site.
fn folder(body: &Map<String, Value>) -> Option<String> {
    let path = strip(body.get("path")?.as_str()?);
    let parts: Vec<&str> = path
        .split('/')
        .filter(|part| !matches!(*part, "" | "."))
        .collect();
    let is_plain = !parts.is_empty() && !parts.iter().any(|part| part.starts_with('.'));
    is_plain.then(|| parts.join("/"))
}

impl Api {
    /// Does something for the page or the computer that asks, for as long as it is signed in.
    pub(super) fn for_asked(
        &self,
        asked: &Asked<'_>,
        profile: &str,
        work: impl FnOnce(&Wish<'_>) -> Made,
    ) -> Answer {
        let wish = Wish {
            profile,
            refusal: &|| self.turned_away(asked, profile),
            is_stopped: &|| false,
        };
        let said = match work(&wish)? {
            Ok((site, views)) => {
                let site = Self::entry(self.origin(asked), &site, views);
                Said::json(StatusCode::OK, &json!({"site": site}))
            }
            Err(said) => said,
        };
        Ok(files::shown(asked, said))
    }

    /// Why a request that was let in gets nothing after all.
    fn turned_away(&self, asked: &Asked<'_>, profile: &str) -> anyhow::Result<Option<Said>> {
        if asked.is_from_computer() {
            return Ok(self.computer(asked)?.err());
        }
        match self.identity(asked)? {
            Some(user) if user.profile == profile => self.refusal(&user),
            _ => Ok(Some(Said::error(StatusCode::UNAUTHORIZED, SIGN_IN_FIRST))),
        }
    }

    pub(super) fn create_site(&self, asked: &Asked<'_>, profile: &str) -> Answer {
        self.for_asked(asked, profile, |wish| self.make_site(wish, &asked.body))
    }

    /// Puts a folder of the workspace online under an address nobody can guess.
    pub(super) fn make_site(&self, wish: &Wish<'_>, body: &Map<String, Value>) -> Made {
        let Some(folder) = folder(body) else {
            return Ok(Err(invalid("path")));
        };
        let root = self.root(wish.profile)?.filter(|root| {
            let parts = workspace::parts(&folder);
            parts.is_ok_and(|parts| workspace::open(root, &parts).is_ok())
        });
        let Some(root) = root else {
            let words = release::text("no_folder");
            return Ok(Err(Said::error(StatusCode::NOT_FOUND, words)));
        };
        let visibility = match body.get("visibility") {
            None => Some(sites::VISIBILITY[0]),
            Some(said) => said
                .as_str()
                .filter(|said| sites::VISIBILITY.contains(said)),
        };
        let Some(visibility) = visibility else {
            return Ok(Err(invalid("visibility")));
        };
        let hours = match sites::hours(body) {
            Ok(hours) => hours.unwrap_or(HOURS),
            Err(said) => return Ok(Err(said)),
        };
        let title = body.get("title").and_then(Value::as_str).map(strip);
        let title = title.filter(|title| !title.is_empty());
        let title = title.map_or_else(|| folder.clone(), sites::title);
        let built = match self.build(wish, &root, &folder, body)? {
            Ok(built) => built,
            Err(said) => return Ok(Err(said)),
        };
        let new = New {
            profile: wish.profile,
            folder: &folder,
            title: &title,
            visibility,
            hours,
            is_first: body.contains_key("build"),
        };
        self.asking(wish, |asks| {
            self.hosting.sites.create(&new, &built.files, asks)
        })
    }

    /// Changes a site; with `releases` its folder's files as they are now become its next release.
    pub(super) fn change_or_release(
        &self,
        wish: &Wish<'_>,
        site: &Site,
        change: Change<'_>,
        releases: Option<&Map<String, Value>>,
    ) -> Made {
        let built = match releases {
            None => None,
            Some(body) => {
                if !self.has_workspaces()? {
                    return Ok(Err(invalid("disabled")));
                }
                let Some(root) = self.root(wish.profile)? else {
                    return Ok(Err(invalid("unavailable")));
                };
                match self.build(wish, &root, &site.folder, body)? {
                    Ok(built) => Some(built),
                    Err(said) => return Ok(Err(said)),
                }
            }
        };
        let files = built.as_ref().map(|built| &built.files);
        let change = Change {
            action: files.map_or(change.action, Action::Release),
            ..change
        };
        self.asking(wish, |asks| {
            self.hosting.sites.change(&site.id, &change, asks)
        })
    }

    /// Makes a change in the store, which asks once more whether it still may.
    fn asking(
        &self,
        wish: &Wish<'_>,
        change: impl FnOnce(&Asks<'_>) -> anyhow::Result<Result<(Site, i64), Refused>>,
    ) -> Made {
        let away = RefCell::new(None);
        let showing = || {
            if let Some(said) = (wish.refusal)()? {
                away.replace(Some(said));
                return Ok(None);
            }
            Ok(Some(Showing {
                left: self.left_to_send(wish.profile)?.0,
                is_shown: self.may_enter(wish.profile)?,
            }))
        };
        let done = change(&Asks {
            showing: &showing,
            is_stopped: wish.is_stopped,
        })?;
        Ok(done.map_err(|why| {
            let away = away.take();
            away.unwrap_or_else(|| sites::refused(&why))
        }))
    }

    /// The account's workspace, `None` while there is none to read.
    fn root(&self, profile: &str) -> anyhow::Result<Option<Inside>> {
        Ok(match self.workspace(profile, false)?.0 {
            files::Access::Folder(root, _) => Some(root),
            files::Access::Refused(_) => None,
        })
    }

    /// Collects the files of a release. One that was checked before says so by its `build`, and must still
    /// be the same.
    fn build(
        &self,
        wish: &Wish<'_>,
        root: &Inside,
        folder: &str,
        body: &Map<String, Value>,
    ) -> anyhow::Result<Result<Built<'_>, Said>> {
        if !self.hosting.releases() {
            return Ok(Err(invalid("disabled")));
        }
        let Some(place) = self.builds.begin(wish.profile, files::PATIENCE) else {
            return Ok(Err(gateway::no_room("")));
        };
        let files = match release::collect(root, folder, wish.is_stopped) {
            Ok(files) => files,
            Err(words) => return Ok(Err(Said::error(StatusCode::BAD_REQUEST, &words))),
        };
        if body
            .get("build")
            .is_some_and(|build| *build != release::fingerprint(&files))
        {
            let words = release::text("rebuilt");
            return Ok(Err(Said::error(StatusCode::CONFLICT, words)));
        }
        Ok(Ok(Built {
            files,
            _place: place,
        }))
    }
}
