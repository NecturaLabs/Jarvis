//! `reddit_search` and `reddit_read`.

use jarvis_program::pyjson::quoted;
use serde::Deserialize;
use serde_json::Value;

use super::{Cause, Failure, Named, Said, Work, no_retry};
use crate::{
    address::reddit_thread,
    archive::{Before, Failed, is_post, is_subreddit},
    facts::{FACTS, plain, say},
    search::{self, Hit},
    text::{cut_inert, start, strip},
};

#[derive(Deserialize)]
pub(super) struct Searches {
    query: String,
    #[serde(default)]
    subreddit: String,
    count: Option<usize>,
}

/// "r/<subreddit>: <title>", as the archive has it.
fn head(post: &Value) -> String {
    let words = |name: &str| post[name].as_str().unwrap_or_default();
    format!("r/{}: {}", words("subreddit"), words("title"))
}

/// "score 3, 5 comments".
fn figures(post: &Value) -> String {
    format!("score {}, {} comments", post["score"], post["comments"])
}

/// What is said when `what` of a thread could not be read, and why, each reason once.
fn unread(what: &str, failures: &[&Failed]) -> Failure {
    let mut why: Vec<&str> = Vec::new();
    for failed in failures {
        if !why.contains(&&*failed.words) {
            why.push(&failed.words);
        }
    }
    let with = [
        ("what", what),
        ("why", &why.join("; ")),
        ("step", no_retry()),
    ];
    Failure {
        cause: failures
            .last()
            .map(|last| Cause::from(*last))
            .unwrap_or_default(),
        ..Failure::own(say("answers", "thread_unread", &with))
    }
}

impl Work {
    /// Finds threads, in one subreddit or all. A subreddit's name that the model made up of the topic
    /// is not refused, which had it guess again and again: its words widen the search, and the answer
    /// says so. Only a name that can be one ever goes into the search's `site:`.
    pub(super) async fn reddit_search(&self, asked: Searches) -> Result<Said, Failure> {
        let subreddit = strip(&asked.subreddit);
        let mut subreddit = subreddit.strip_prefix("r/").unwrap_or(subreddit);
        let mut query = asked.query;
        self.may_send(&format!("{query} {subreddit}")).await?;
        let mut widened = String::new();
        if !subreddit.is_empty() && !is_subreddit(subreddit) {
            let words = subreddit.split(|c: char| !c.is_ascii_alphanumeric());
            let words: Vec<_> = words.filter(|word| !word.is_empty()).collect();
            query = strip(&format!("{query} {}", words.join(" "))).to_owned();
            widened = say("answers", "widened", &[("subreddit", &quoted(subreddit))]);
            subreddit = "";
        }
        let count = asked.count.unwrap_or(self.set.results);
        let site = if subreddit.is_empty() {
            "reddit.com".into()
        } else {
            format!("reddit.com/r/{subreddit}")
        };
        let service = &self.set.service;
        let found = search::pages(&self.client, service, &query, &site, count * 2).await;
        let hits = self.searched(found, |found| &found.engines)?.hits;
        let mut threads: Vec<(String, String, Hit)> = Vec::new();
        for hit in hits {
            let Some((post, sub)) = reddit_thread(&hit.url) else {
                continue;
            };
            if threads.iter().all(|(known, ..)| *known != post) {
                threads.push((post, sub, hit));
            }
            if threads.len() >= count {
                break;
            }
        }
        if threads.is_empty() {
            let none = plain("answers", "no_threads");
            return Ok(Said {
                text: format!("{widened}{none}"),
                ..Said::default()
            });
        }
        let ids: Vec<String> = threads.iter().map(|(post, ..)| post.clone()).collect();
        let first = self.found().list_posts(ids.iter().map(String::as_str));
        let archive = &self.of.archive;
        let archived = archive.posts(&self.client, &ids, &Before::default()).await;
        let archived = archived.unwrap_or_default();
        let mut text = format!("{widened}Reddit threads for {}:", quoted(&query));
        let mut found = self.found();
        for (number, (id, sub, hit)) in (first..).zip(&threads) {
            found.renew_post(id);
            let post = archived.iter().find(|post| post["id"] == **id);
            let head = post.map_or_else(|| format!("r/{sub}: {}", hit.title), head);
            found.head(id, &head);
            found.take([&*head, &*hit.snippet]);
            let figures = post.map(|post| format!(" ({})", figures(post)));
            let figures = figures.unwrap_or_default();
            text.push_str(&format!("\n{number}. {head}{figures} [post_id {id}]"));
            if !hit.snippet.is_empty() {
                text.push_str(&format!("\n   {}", hit.snippet));
            }
        }
        Ok(Said::of_the_web(text, String::new()))
    }

    /// Reads a thread by its post's id or a result's number.
    pub(super) async fn reddit_read(&self, asked: &Named) -> Result<Said, Failure> {
        let post = self.of.named(asked, false)?;
        self.thread(&post).await
    }

    /// The post and its best comments. Without the post, what a search said of it stands in its place
    /// when the comments came.
    pub(super) async fn thread(&self, post: &str) -> Result<Said, Failure> {
        let id = post.to_lowercase();
        if !is_post(&id) {
            return Err(Failure::own(plain("answers", "no_post_id")));
        }
        self.found().renew_post(&id);
        let (archive, before) = (&self.of.archive, Before::default());
        let ids = std::slice::from_ref(&id);
        let posts = archive.posts(&self.client, ids, &before).await;
        let most = self.set.comments;
        let comments = archive.comments(&self.client, &id, most, &before).await;
        let (post, refused) = match posts {
            Ok(posts) => (posts.into_iter().find(|post| post["id"] == *id), None),
            Err(failed) => (None, Some(failed)),
        };
        let comments = comments.map_err(|failed| match &refused {
            None => unread("the thread's comments", &[&failed]),
            Some(refused) => unread("the thread", &[refused, &failed]),
        })?;
        let mut parts = match &post {
            Some(post) => vec![format!("{} ({})", head(post), figures(post))],
            None => {
                let head = self.found().head_of(&id).map(str::to_owned);
                let head = head.filter(|head| !head.is_empty() && !comments.is_empty());
                vec![head.ok_or_else(|| match &refused {
                    Some(refused) => unread("the thread's post", &[refused]),
                    None => Failure {
                        cause: Cause::NoThread,
                        ..Failure::own(plain("answers", "no_thread"))
                    },
                })?]
            }
        };
        let limits = &FACTS.answers;
        let body = post.as_ref().and_then(|post| post["body"].as_str());
        if let Some(body) = body.filter(|body| !body.is_empty()) {
            parts.push(format!("Post: {}", start(body, limits.post)));
        }
        if comments.is_empty() {
            parts.push(plain("answers", "no_comments").into());
        } else {
            parts.push("Top comments:".into());
            parts.extend(comments.iter().map(|comment| {
                let body = comment["body"].as_str().unwrap_or_default();
                format!(
                    "- (score {}) {}",
                    comment["score"],
                    start(body, limits.comment)
                )
            }));
        }
        self.found().take(parts.iter().map(String::as_str));
        let text = parts.join("\n");
        let shown = cut_inert(&text, self.set.page_chars).to_owned();
        Ok(Said::of_the_web(shown, String::new()))
    }
}
