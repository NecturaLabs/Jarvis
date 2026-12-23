//! Keep follow-up searches scoped to public identifiers. Never re-send URL queries,
//! fragments, article slugs, or the user's find phrase to the search engine.
use jarvis_contracts::{Json, TEXTS};
use jiff::{Span, Timestamp, tz::TimeZone};
use regex::Regex;
use reqwest::Url;
use serde_json::{Value, json};
use std::{
    sync::{LazyLock, atomic::AtomicBool},
    thread,
};

use crate::{
    Gateway, SearchLimits,
    http::{Failure, Result},
    tools::{answer, disabled, required},
};

/// What the server says when a look-up failed. It decides what to try next.
const FAILURE: Json = TEXTS.at("web_failure");
const SEARCH: &str = "/gateway/v1/web/search";
const REDDIT_SEARCH: &str = "/gateway/v1/reddit/search";
static REDDIT: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"^/r/([a-zA-Z0-9_]{2,21})(?:/(?:new|hot|top|rising|",
        r"comments/([a-z0-9]{1,12})(?:/[^/]*)?))?/?$"
    ))
    .unwrap()
});
static LISTING: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(concat!(
        r"^((?:/[a-z]{2,20})?/(?:news|announcements|blog|updates?|releases?|changelog|patch-notes)",
        r"(?:/(?:updates?|maintenance|announcements|events?|patch-notes))?)",
        r"(?:/([0-9]{1,10})(?:/[a-z0-9-]+)?)?/?$"
    ))
    .unwrap()
});
static PUBLIC: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"^(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,24}$").unwrap());
static ITEM: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?m)^[0-9]+\. [^\n]+\n   (https?://\S+)\n   [^\n]+").unwrap());

fn public_parts(address: &str) -> Option<(String, &str)> {
    let (scheme, rest) = address.split_once("://")?;
    if !matches!(scheme, "http" | "https") {
        return None;
    }
    let page = rest.split(['?', '#']).next()?;
    let (host, path) = page.split_at(page.find('/')?);
    let host = host.to_ascii_lowercase();
    if !PUBLIC.is_match(&host)
        || path.contains('\\')
        || path.split('/').any(|s| matches!(s, "." | ".."))
    {
        return None;
    }
    Some((host, path))
}

fn reddit(host: &str) -> bool {
    host == "reddit.com" || host.ends_with(".reddit.com")
}

fn matches_section(text: &str, host: &str, prefix: &str) -> String {
    let mut kept = Vec::new();
    for item in ITEM.captures_iter(text) {
        if let Some((site, path)) = public_parts(&item[1])
            && site == host
            && (path == prefix
                || path
                    .strip_prefix(prefix)
                    .is_some_and(|s| s.starts_with('/')))
        {
            kept.push(item.get(0).unwrap().as_str());
        }
    }
    kept.join("\n")
}

impl Gateway {
    fn fallback_search(
        &self,
        args: &Value,
        cancel: &AtomicBool,
        searches: &mut SearchLimits,
    ) -> Result<Value> {
        let result = self.research_request(SEARCH, args, cancel);
        match &result {
            Ok(data) => searches.record("web_search", data["ok"] == true),
            Err(error) if error.dispatched => searches.record("web_search", false),
            Err(_) => {}
        }
        result
    }

    fn research_request(&self, route: &str, args: &Value, cancel: &AtomicBool) -> Result<Value> {
        let mut body = args.clone();
        if self.for_callers {
            // The server checks their look-ups on every account (ADR 0078).
            body["callers"] = json!(true);
        }
        let data = self.session.json("POST", route, &body, cancel)?;
        let text = data["text"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .ok_or_else(|| {
                Failure::new(
                    "invalid_response",
                    "The search server returned no usable text.",
                )
                .sent()
            })?;
        let mut result = answer(data["ok"] == true, text, "web");
        if result["ok"] == true {
            // A search begins with a line that repeats the words it was asked for.
            let shown = match route {
                SEARCH | REDDIT_SEARCH => text.split_once('\n').map(|(_, found)| found),
                _ => Some(text),
            };
            if let Some(shown) = shown {
                result["gives"] = json!([shown]);
            }
        }
        if data["ok"] == false && data["reason"] == "challenge" {
            result["reason"] = json!("challenge");
        }
        Ok(result)
    }

    /// Open the first `count` results a search listed, side by side. A page that cannot be read
    /// is left out. Reddit has its own reader.
    pub fn read_results(
        &self,
        found: &str,
        query: &str,
        count: usize,
        cancel: &AtomicBool,
    ) -> Vec<(String, String)> {
        let addresses: Vec<&str> = ITEM
            .captures_iter(found)
            .filter_map(|item| item.get(1))
            .map(|m| m.as_str())
            .filter(|s| public_parts(s).is_some_and(|(host, _)| !reddit(&host)))
            .take(count)
            .collect();
        thread::scope(|scope| {
            let reads: Vec<_> = addresses
                .iter()
                .map(|url| {
                    let args = json!({"url":url,"find":query});
                    scope
                        .spawn(move || self.research_request("/gateway/v1/web/read", &args, cancel))
                })
                .collect();
            reads
                .into_iter()
                .zip(&addresses)
                .filter_map(|(read, url)| {
                    let page = read.join().ok()?.ok().filter(|page| page["ok"] == true)?;
                    Some(((*url).to_owned(), page["text"].as_str()?.to_owned()))
                })
                .collect()
        })
    }

    pub(crate) fn lookup(
        &self,
        name: &str,
        args: &Value,
        cancel: &AtomicBool,
        searches: &mut SearchLimits,
    ) -> Result<Value> {
        let route = match name {
            "web_search" => SEARCH,
            "reddit_search" => REDDIT_SEARCH,
            "reddit_read" => "/gateway/v1/reddit/read",
            _ => "/gateway/v1/web/read",
        };
        if name != "web_read" {
            return self.research_request(route, args, cancel);
        }
        let address = required(args, "url")?;
        if self.disabled.contains("reddit_read")
            && let Ok(url) = Url::parse(address)
            && url.host_str().is_some_and(reddit)
            && url.path().contains("/comments/")
        {
            return Err(disabled());
        }
        let mut result = self.research_request(route, args, cancel)?;
        if result["ok"] == true {
            result["reference"] = json!(address.split(['?', '#']).next().unwrap_or_default());
            return Ok(result);
        }
        if searches.exhausted("web_search")
            || result["reason"] == "challenge"
            || self.disabled.contains("web_search")
        {
            return Ok(result);
        }
        let Some((host, path)) = public_parts(address) else {
            return Ok(result);
        };
        let text = result["text"].as_str().unwrap_or_default();
        if matches!(
            host.as_str(),
            "reddit.com" | "old.reddit.com" | "www.reddit.com" | "m.reddit.com"
        ) && !searches.exhausted("reddit_search")
            && !self.disabled.contains("reddit_search")
            && let Some(parts) = REDDIT.captures(path)
            && ["lookup", "reddit_thread", "reddit", "refused", "no_text"]
                .iter()
                .any(|failure| text == FAILURE.at(failure).words())
        {
            let mut query = format!("site:reddit.com/r/{}", &parts[1]);
            if let Some(post) = parts.get(2) {
                query.push_str(&format!("/comments/{}", post.as_str()))
            }
            let found =
                self.fallback_search(&json!({"query":query,"count":5}), cancel, searches)?;
            let snippets = found["text"].as_str().unwrap_or_default();
            let text = if found["ok"] == true {
                format!(
                    "Reddit page unavailable. Search snippets only. The feed and comments are unverified. Check dates before describing recent activity.\n{snippets}"
                )
            } else {
                format!("{text} Search fallback failed: {snippets}")
            };
            let mut result = answer(false, text, "web");
            if found["ok"] == true {
                result["gives"] = found["gives"].clone();
            }
            return Ok(result);
        }
        if text != FAILURE.at("no_text").words()
            || reddit(&host)
            || [
                ".local",
                ".internal",
                ".lan",
                ".home",
                ".arpa",
                ".localhost",
                ".onion",
            ]
            .iter()
            .any(|s| host.ends_with(s))
        {
            return Ok(result);
        }
        let Some(parts) = LISTING.captures(path) else {
            return Ok(result);
        };
        let section = &parts[1];
        let article = parts.get(2);
        let prefix = article.map_or_else(
            || section.to_owned(),
            |id| format!("{section}/{}", id.as_str()),
        );
        let mut query = format!("site:{host}{prefix}");
        if article.is_none() {
            let date = Timestamp::now()
                .to_zoned_datetime(TimeZone::UTC)
                .date()
                .saturating_sub(Span::new().days(90))
                .first_of_month();
            query.push_str(&format!(" after:{date}"));
        }
        if query.len() > 200 {
            return Ok(result);
        }
        let mut found =
            self.fallback_search(&json!({"query":query,"count":5}), cancel, searches)?;
        if found["ok"] == false
            && !searches.exhausted("web_search")
            && article.is_none()
            && found["text"]
                .as_str()
                .is_some_and(|s| s == FAILURE.at("search").words())
        {
            let mut terms = section.replace('/', " ");
            if section.ends_with("/news/update") || section.ends_with("/news/updates") {
                terms.push_str(" patch notes")
            }
            found = self.fallback_search(
                &json!({"query":format!("site:{host}{terms}"),"count":5}),
                cancel,
                searches,
            )?;
        }
        let snippets = found["text"].as_str().unwrap_or_default();
        if found["ok"] != true {
            return Ok(answer(
                false,
                format!("{text} Search fallback failed: {snippets}"),
                "web",
            ));
        }
        let matches = matches_section(snippets, &host, &prefix);
        if matches.is_empty() {
            return Ok(result);
        }
        let mut result = answer(
            true,
            format!(
                "Indexed search snippets only. The original page did not return readable text.\nCheck dates and cite the listed links.\n{matches}"
            ),
            "web",
        );
        result["snippets_only"] = json!(true);
        result["gives"] = json!([matches]);
        Ok(result)
    }
}
