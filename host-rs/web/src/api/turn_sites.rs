//! What a request does with its account's sites: it begins with how they are, and once its reply is done
//! the one change it proposed is made.

use jarvis_contracts::{Json, TEXTS};
use serde_json::{Map, Value, json};

use super::{
    Api, Said,
    releases::{Made, Wish},
    sites,
};
use crate::{
    runs::engine::{Begun, Proposal, Receipt, Sites},
    store::sites::Site,
};

const SAID: Json = TEXTS.at("site_receipt");

fn says(name: &str) -> Receipt {
    Receipt {
        text: SAID.at(name).words().to_owned(),
        ..Receipt::default()
    }
}

fn unchanged(said: &Said) -> Receipt {
    Receipt {
        text: SAID.at("unchanged").words().replace("{why}", &said.words()),
        ..Receipt::default()
    }
}

impl Sites for Api {
    /// The account's sites for a request that begins. One that goes on after a restart gets those it
    /// began with: what it proposes is held to them. If it had begun to change one, nobody knows how that
    /// ended, and it changes none again.
    fn begin(&self, profile: &str, request: &str, goes_on: bool) -> anyhow::Result<Begun> {
        let sites = &self.hosting.sites;
        let origin = self.hosting.origin().to_owned();
        if goes_on {
            let (sites, is_claimed) = sites.kept(profile, request)?;
            let changed = is_claimed.then(|| SAID.at("unconfirmed").words());
            return Ok(Begun {
                sites,
                origin,
                changed,
            });
        }
        let rows = sites.of(profile)?;
        let rows = rows
            .iter()
            .map(|(site, views)| Self::entry("", site, *views));
        Ok(Begun {
            sites: sites.keep(profile, request, &rows.collect())?,
            origin,
            changed: None,
        })
    }

    /// Makes it once, and only as the user saw it.
    fn end(&self, asked: &Proposal) -> anyhow::Result<Receipt> {
        let change = &asked.change;
        let id = change.get("id").filter(|id| !id.is_null());
        let rows = asked.sites.as_array().map_or(&[][..], Vec::as_slice);
        let row = id.and_then(|id| rows.iter().find(|row| row["id"] == *id));
        // What others see waits for the words that the request never took: they may take it back.
        let is_public = change
            .get("action")
            .is_some_and(|action| action == "public")
            || change
                .get("visibility")
                .is_some_and(|shown| shown == "public")
            || row.is_some_and(|row| row["visibility"] != "private");
        if is_public && asked.has_words_left {
            return Ok(says("waiting"));
        }
        let sites = &self.hosting.sites;
        if !sites.claim(&asked.profile, &asked.request)? {
            return Ok(says("unconfirmed"));
        }
        let is_stopped = &*asked.is_stopped;
        if is_stopped() {
            return Ok(Receipt::default());
        }
        let Some(action) = change.get("action").and_then(Value::as_str) else {
            return Ok(says("conflict"));
        };
        let is_as_seen = match row {
            Some(row) => {
                let revision = change.get("revision").unwrap_or(&Value::Null);
                let is_same = row["revision"]
                    .as_i64()
                    .is_some_and(|seen| sites::is_number(revision, seen));
                is_same && (action != "build" || change.get("path") == Some(&row["path"]))
            }
            None => id.is_none() && action == "build",
        };
        if !is_as_seen {
            return Ok(says("conflict"));
        }
        let wish = Wish {
            profile: &asked.profile,
            refusal: &|| Ok(None), // Whoever signs out or loses the site has the request stopped.
            is_stopped,
        };
        let id = id.and_then(Value::as_str);
        if action == "stop" {
            let site = match self.site_of(&asked.profile, id)? {
                Ok(site) => site,
                Err(said) => return Ok(unchanged(&said)),
            };
            let revision = change.get("revision");
            let done = self.stop_hosting(&site, revision, is_stopped)?;
            return Ok(done.map_or_else(
                |said| unchanged(&said),
                |()| Receipt {
                    may_be_made: true,
                    ..says("stopped")
                },
            ));
        }
        match self.proposed(&wish, id, action, change)? {
            Ok((site, _)) => Ok(Receipt {
                may_be_made: true,
                ..self.receipt(&site)?
            }),
            Err(said) => Ok(unchanged(&said)),
        }
    }
}

impl Api {
    fn proposed(
        &self,
        wish: &Wish<'_>,
        id: Option<&str>,
        action: &str,
        change: &Map<String, Value>,
    ) -> Made {
        let mut body = Map::new();
        let mut takes = |name: &str| {
            if let Some(value) = change.get(name) {
                body.insert(name.to_owned(), value.clone());
            }
        };
        takes("revision");
        let does = match action {
            "build" if change.get("build").is_some_and(Value::is_string) => {
                if id.is_none() {
                    return self.make_site(wish, change);
                }
                takes("build");
                takes("ttl_hours");
                Some("release")
            }
            "resume" => {
                takes("ttl_hours");
                Some("resume")
            }
            "rollback" => Some("rollback"),
            "rename" => {
                body.insert(
                    "title".to_owned(),
                    change.get("title").cloned().unwrap_or_default(),
                );
                None
            }
            shown if sites::VISIBILITY.contains(&shown) => {
                body.insert("visibility".to_owned(), shown.into());
                None
            }
            _ => {
                let words = SAID.at("action").words();
                return Ok(Err(Said::error(http::StatusCode::BAD_REQUEST, words)));
            }
        };
        if let Some(does) = does {
            body.insert("action".to_owned(), does.into());
        }
        body.entry("revision").or_insert(Value::Null);
        let site = match self.site_of(wish.profile, id)? {
            Ok(site) => site,
            Err(said) => return Ok(Err(said)),
        };
        let made = self.changed(wish, &site, &body)?;
        let Some(shown) = change.get("visibility").filter(|_| action == "build") else {
            return Ok(made);
        };
        // It is updated, and opened to everyone with the same words.
        match made {
            Ok((site, _)) if *shown != site.visibility => {
                let body = json!({"revision": site.revision, "visibility": shown});
                self.changed(wish, &site, body.as_object().unwrap_or(&Map::new()))
            }
            made => Ok(made),
        }
    }

    /// Says where the site is, if it is still as it was made and shows a page.
    fn receipt(&self, made: &Site) -> anyhow::Result<Receipt> {
        let sites = &self.hosting.sites;
        let live = sites.get(&made.id)?;
        let live = live.filter(|live| live.revision == made.revision);
        let Some(live) = live else {
            return Ok(says("refresh"));
        };
        if sites.file(&live, "index.html")?.is_none() {
            return Ok(says("refresh"));
        }
        let url = format!("{}{}/", sites::PREFIX, live.id);
        let text = SAID.at("released").words();
        let text = text
            .replace("{url}", &format!("{}{url}", self.hosting.origin()))
            .replace("{visibility}", &live.visibility)
            .replace("{revision}", &live.revision.to_string());
        let site = json!({"url": url, "visibility": live.visibility, "revision": live.revision});
        Ok(Receipt {
            text,
            site: Some(site),
            ..Receipt::default()
        })
    }
}
