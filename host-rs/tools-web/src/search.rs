//! Searching through the SearXNG service on this PC.

use std::collections::BTreeSet;

use http::StatusCode;
use serde::Serialize;
use serde_json::{Value, json};

use crate::{
    address::{fetchable, host, openable},
    client::{Client, Manner, Reach},
    facts::{FACTS, say, seconds},
    found::Image,
    service::{self, words},
    text::{cut, one_line},
};

const LARGEST: usize = 16 * 1024 * 1024; // pictures come with small ones written into the answer

/// Why a search gave nothing. With `outside`, the words hold what the engines said.
pub struct Failed {
    pub words: String,
    pub outside: bool,
    /// Which engines answered and which did not, when the service said.
    pub engines: Option<Value>,
}

/// A result: someone else's title and snippet, and the page's address.
#[derive(Clone, Debug, Serialize)]
pub struct Hit {
    pub title: String,
    pub url: String,
    pub snippet: String,
}

/// What a search found, with the service's own answers.
#[derive(Debug, Serialize)]
pub struct Pages {
    pub hits: Vec<Hit>,
    pub answers: Vec<String>,
    pub engines: Value,
}

#[derive(Debug, Serialize)]
pub struct Pictures {
    pub pictures: Vec<Image>,
    pub engines: Value,
}

fn clean(value: Option<&Value>, characters: usize) -> String {
    cut(one_line(&words(value)), characters)
}

fn failed(name: &str) -> Failed {
    Failed {
        words: say("search", name, &[]),
        outside: false,
        engines: None,
    }
}

async fn answer(
    client: &Client,
    service: &str,
    mut query: Vec<(&str, String)>,
) -> Result<Value, Failed> {
    query.push(("format", "json".into()));
    query.push(("safesearch", "1".into()));
    let limits = &FACTS.limits;
    let manner = Manner {
        reach: Reach::ThisPc,
        connect: seconds(limits.search_connect_s),
        silence: seconds(limits.search_s),
    };
    let address = format!("{}/search", service.trim_end_matches('/'));
    let said = service::ask(client, &address, &query, manner, LARGEST)
        .await
        .map_err(|_| failed("down"))?;
    if said.status != StatusCode::OK {
        return Err(failed("error"));
    }
    let answer: Value = service::json(&said.body).ok_or_else(|| failed("unreadable"))?;
    if results(&answer).next().is_none() {
        // Engines that refuse this PC leave an empty answer that does not mean "nothing found".
        let refused = refusals(&answer["unresponsive_engines"]);
        if !refused.is_empty() {
            return Err(Failed {
                words: say("search", "engines", &[("refused", &refused)]),
                outside: true,
                engines: Some(engines(&answer)),
            });
        }
    }
    Ok(answer)
}

fn list(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

fn results(answer: &Value) -> impl Iterator<Item = &Value> {
    list(&answer["results"])
        .iter()
        .filter(|item| item.is_object())
}

/// The engines that did not answer, each as "name: reason".
fn refusals(engines: &Value) -> String {
    let limits = &FACTS.limits;
    let named = list(engines).iter().take(limits.search_refusals);
    let named = named.map(|engine| {
        let parts = engine
            .as_array()
            .map_or(std::slice::from_ref(engine), Vec::as_slice);
        let parts = parts.iter().take(2);
        let parts: Vec<String> = parts
            .filter(|part| !words(Some(part)).is_empty())
            .map(|part| clean(Some(part), limits.search_reason))
            .collect();
        parts.join(": ")
    });
    let named: Vec<String> = named.filter(|name| !name.is_empty()).collect();
    named.join(", ")
}

/// Which engines gave results and which gave none, by name only, for the log.
fn engines(answer: &Value) -> Value {
    let name = |engine: &Value| clean(Some(engine), FACTS.limits.search_engine);
    let named = |engine: &&Value| !words(Some(engine)).is_empty();
    let answered: BTreeSet<String> = results(answer)
        .flat_map(|result| list(&result["engines"]))
        .filter(named)
        .map(name)
        .collect();
    let silent: BTreeSet<String> = list(&answer["unresponsive_engines"])
        .iter()
        .map(|engine| match engine.as_array() {
            Some(parts) => parts.first().unwrap_or(&Value::Null),
            None => engine,
        })
        .filter(named)
        .map(name)
        .collect();
    json!({"answered": answered, "silent": silent})
}

/// Up to `limit` results for `query`, from `site` alone when it names one, and the direct answers.
pub async fn pages(
    client: &Client,
    service: &str,
    query: &str,
    site: &str,
    limit: usize,
) -> Result<Pages, Failed> {
    let query = if site.is_empty() {
        query.to_owned()
    } else {
        format!("site:{site} {query}")
    };
    let answer = answer(client, service, vec![("q", query)]).await?;
    let limits = &FACTS.limits;
    let mut hits: Vec<Hit> = Vec::new();
    for result in results(&answer) {
        let address = words(result.get("url"));
        if !openable(&address) || hits.iter().any(|hit| hit.url == address) {
            continue;
        }
        let mut title = clean(result.get("title"), limits.search_title);
        if title.is_empty() {
            title = host(&address);
        }
        hits.push(Hit {
            title,
            url: address,
            snippet: clean(result.get("content"), limits.search_snippet),
        });
        if hits.len() >= limit {
            break;
        }
    }
    Ok(Pages {
        hits,
        answers: direct(&answer),
        engines: engines(&answer),
    })
}

/// SearXNG's own answers and infoboxes, one line each.
fn direct(answer: &Value) -> Vec<String> {
    let limits = &FACTS.limits;
    let answers = list(&answer["answers"]).iter().filter_map(|item| {
        let said = match item {
            Value::String(_) => Some(item),
            Value::Object(fields) => fields.get("answer"),
            _ => return None,
        };
        Some(clean(said, limits.search_answer))
    });
    let boxes = list(&answer["infoboxes"]).iter();
    let boxes = boxes.filter(|item| item.is_object()).map(|item| {
        let title = clean(item.get("infobox"), limits.search_title);
        let content = words(item.get("content"));
        let whole = if title.is_empty() || content.is_empty() {
            content
        } else {
            format!("{title}: {content}")
        };
        cut(one_line(&whole), limits.search_answer)
    });
    let mut found: Vec<String> = Vec::new();
    for said in answers.chain(boxes) {
        if !said.is_empty() && !found.contains(&said) {
            found.push(said);
        }
    }
    found.truncate(limits.search_answers);
    found
}

/// Up to `limit` pictures for `query` that Jarvis may fetch, each once.
pub async fn pictures(
    client: &Client,
    service: &str,
    query: &str,
    limit: usize,
) -> Result<Pictures, Failed> {
    let asked = vec![("q", query.to_owned()), ("categories", "images".into())];
    let answer = answer(client, service, asked).await?;
    let mut found: Vec<Image> = Vec::new();
    for result in results(&answer) {
        let picture = words(result.get("img_src"));
        if !fetchable(&picture) || found.iter().any(|one| one.image_url == picture) {
            continue;
        }
        let page = Some(words(result.get("url"))).filter(|page| openable(page));
        let mut title = clean(result.get("title"), FACTS.limits.search_title);
        if title.is_empty() {
            title = host(page.as_ref().unwrap_or(&picture));
        }
        let (width, height) = size(&words(result.get("resolution")));
        let small = Some(words(result.get("thumbnail_src")))
            .filter(|small| *small != picture && fetchable(small));
        found.push(Image {
            title,
            image_url: picture,
            page_url: page.unwrap_or_default(),
            width,
            height,
            thumbnail_url: small.unwrap_or_default(),
        });
        if found.len() >= limit {
            break;
        }
    }
    Ok(Pictures {
        pictures: found,
        engines: engines(&answer),
    })
}

/// "1920x1080", with any space around, or zeros.
fn size(text: &str) -> (u64, u64) {
    let side = |text: &str| {
        let text = text.trim_matches(crate::text::is_space);
        let digits = (1..=6).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_digit());
        digits.then(|| text.parse().ok()).flatten()
    };
    text.split_once(['x', 'X', '×'])
        .and_then(|(width, height)| Some((side(width)?, side(height)?)))
        .unwrap_or_default()
}
