//! What Jarvis looks up on the web.
//!
//! [`Web::call`] answers one tool call. The network is reached only through [`client`], where
//! [`guard`] checks each connection. What a conversation remembers, such as the numbers of its
//! results and the sites that refused, belongs to the caller: every answer holds what it needs for
//! that (the address after redirects, the site's status, the refusal), and a [`page::Gate`] is asked
//! before a redirect is followed. What a search or a place may carry off this PC is decided in
//! `jarvis-outgoing`, before the network is asked.

pub mod address;
pub mod alike;
pub mod answers;
pub mod archive;
pub mod body;
pub mod client;
pub mod facts;
pub mod forecast;
pub mod found;
pub mod guard;
pub mod page;
pub mod passages;
mod places;
pub mod proxy;
pub mod reading;
pub mod search;
pub mod service;
pub mod text;
mod tools;
mod weather;
pub mod wire;
pub mod zonetimes;

use std::{path::PathBuf, sync::Arc};

use base64::{Engine as _, prelude::BASE64_STANDARD};
use jarvis_outgoing::{Known, place_refusal, search_refusal};
use serde::{Deserialize, de::DeserializeOwned};
use serde_json::{Value, json};

use crate::{
    archive::{Archive, Before},
    client::{Client, Kept},
    page::{Ask, Cookies, Gate},
    tools::{FoundHome, Setting},
    wire::Wire,
};

/// What one conversation's tools remember between calls: connections, cookies, Reddit's archive, the
/// home.
#[derive(Default)]
pub struct Session {
    kept: Kept,
    cookies: Cookies,
    archive: Archive,
    home: FoundHome,
}

pub struct Web {
    client: Client,
}

/// A call this crate cannot answer: the caller asked for something it does not know.
#[derive(Debug, PartialEq, Eq)]
pub struct Unknown;

#[derive(Deserialize)]
struct Search {
    service: String,
    query: String,
    #[serde(default)]
    site: String,
    limit: usize,
}

#[derive(Deserialize)]
struct Page {
    url: String,
    #[serde(default)]
    picture: bool,
    limit: usize,
}

#[derive(Deserialize)]
struct Posts {
    ids: Vec<String>,
    #[serde(flatten)]
    before: Before,
}

#[derive(Deserialize)]
struct Comments {
    id: String,
    limit: usize,
    #[serde(flatten)]
    before: Before,
}

fn read<T: DeserializeOwned>(args: Value) -> Result<T, Unknown> {
    serde_json::from_value(args).map_err(|_| Unknown)
}

impl Web {
    /// Connects through `wire`. `networks` is where Linux lists this PC's networks: `/proc/net`.
    pub fn new(wire: Arc<dyn Wire>, networks: impl Into<PathBuf>) -> Self {
        Self {
            client: Client::new(wire, networks),
        }
    }

    /// Answers one call. A result has `ok`, `text` and `origin`: "web" when it holds outside text.
    pub async fn call(
        &self,
        session: &Session,
        name: &str,
        args: Value,
        setting: &Value,
        gate: &dyn Gate,
    ) -> Result<Value, Unknown> {
        let client = &self.client.keeping(&session.kept);
        match name {
            "time_now" | "weather" => {
                // A caller that does not say it counts as after text from outside.
                let outside = setting["outside"] != false;
                let place = args["place"].as_str().unwrap_or_default();
                if let Some(why) = place_refusal(place, outside) {
                    return Ok(
                        json!({"ok": false, "refused": true, "text": why, "origin": "tool"}),
                    );
                }
                let setting: Setting = read(setting.clone())?;
                if name == "time_now" && !places::known() {
                    return Err(Unknown);
                }
                let words = if name == "time_now" {
                    tools::time_now(client, read(args)?, &setting).await
                } else {
                    tools::weather(client, read(args)?, &setting, &session.home).await
                };
                Ok(match words {
                    Ok(words) => json!({
                        "ok": true,
                        "text": words.text,
                        "origin": "tool",
                        "spoken": words.spoken,
                        "note": words.note,
                    }),
                    Err(text) => json!({"ok": false, "text": text, "origin": "tool"}),
                })
            }
            "find_pages" | "find_pictures" => {
                let Search {
                    service,
                    query,
                    site,
                    limit,
                } = read(args)?;
                // The caller knows the user's details and what was read, and checked by them. A
                // secret does not leave whatever it knows.
                let asked = format!("{query} {site}");
                if let Some(why) = search_refusal(&asked, &Known::default()) {
                    return Ok(json!({
                        "ok": false,
                        "refused": true,
                        "text": why,
                        "origin": "tool",
                        "engines": null,
                    }));
                }
                let found = if name == "find_pages" {
                    let found = search::pages(client, &service, &query, &site, limit).await;
                    found.map(|found| json!(found))
                } else {
                    let found = search::pictures(client, &service, &query, limit).await;
                    found.map(|found| json!(found))
                };
                Ok(match found {
                    Ok(found) => json!({"ok": true, "text": "", "origin": "web", "found": found}),
                    Err(failed) => {
                        let origin = if failed.outside { "web" } else { "tool" };
                        json!({
                            "ok": false,
                            "text": failed.words,
                            "origin": origin,
                            "engines": failed.engines,
                        })
                    }
                })
            }
            "fetch" => {
                let asked: Page = read(args)?;
                let ask = Ask {
                    address: &asked.url,
                    picture: asked.picture,
                    limit: asked.limit,
                };
                Ok(
                    match page::fetch(client, &session.cookies, ask, gate).await {
                        Ok(page) => json!({
                            "ok": true,
                            "text": "",
                            "origin": "web",
                            "url": page.address,
                            "kind": page.kind,
                            "content_type": page.content_type,
                            "data": BASE64_STANDARD.encode(page.data),
                        }),
                        Err(failed) => json!({
                            "ok": false,
                            "text": failed.words,
                            "origin": "tool",
                            "status": failed.status,
                            "url": failed.address,
                            "no_shared_tls": failed.no_shared_tls,
                        }),
                    },
                )
            }
            "reddit_posts" => {
                let Posts { ids, before } = read(args)?;
                let found = session.archive.posts(client, &ids, &before).await;
                Ok(archived(found, session.archive.pause()))
            }
            "reddit_comments" => {
                let Comments { id, limit, before } = read(args)?;
                let found = session.archive.comments(client, &id, limit, &before).await;
                Ok(archived(found, session.archive.pause()))
            }
            _ => Err(Unknown),
        }
    }
}

fn archived(found: Result<Vec<Value>, archive::Failed>, pause: f64) -> Value {
    match found {
        Ok(found) => {
            json!({"ok": true, "text": "", "origin": "web", "found": found, "pause": pause})
        }
        Err(failed) => {
            let (left, why) = failed.left;
            json!({
                "ok": false,
                "text": failed.words,
                "origin": "tool",
                "busy": failed.busy,
                "left": left,
                "why": why,
                "pause": pause,
            })
        }
    }
}
