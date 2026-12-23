//! Reddit's posts and comments from the Arctic Shift archive, since Reddit refuses programs.
//!
//! The archive is shared and free, so requests are spaced out, one that says it is busy is left
//! alone for as long as it asks, and what was read is kept for a while.

use std::{
    collections::HashMap,
    fmt,
    hash::{BuildHasher as _, RandomState},
    marker::PhantomData,
    sync::{Mutex, PoisonError},
    time::{Duration, SystemTime},
};

use http::{HeaderMap, StatusCode};
use serde::{
    Deserialize, Deserializer,
    de::{IgnoredAny, MapAccess, SeqAccess, Visitor, value::MapAccessDeserializer},
};
use serde_json::{Value, json};
use tokio::time::{Instant, sleep, sleep_until};

use crate::{
    client::{Client, Manner, text_of},
    facts::{FACTS, say, seconds},
    service::{self, Problem, words},
    text::one_line,
};

/// Why the archive gave nothing. `busy` is how long it asks to be left alone, when it does.
#[derive(Debug)]
pub struct Failed {
    pub words: String,
    pub busy: Option<f64>,
    /// How long the look-up is left alone from now, and the failure that is why ("" for a busy one).
    pub left: (f64, String),
}

/// What the caller knows of the archive from before: another program may have asked it since.
#[derive(Default, Deserialize)]
#[serde(default)]
pub struct Before {
    pub left_alone: LeftAlone,
    /// Seconds until the next request may start.
    pub pause: f64,
}

#[derive(Default, Deserialize)]
#[serde(default)]
pub struct LeftAlone {
    seconds: f64,
    why: String,
}

impl Failed {
    fn because(name: &str) -> Self {
        Self {
            words: say("reddit", name, &[]),
            busy: None,
            left: (0.0, String::new()),
        }
    }

    fn busy(wait: f64) -> Self {
        let whole = wait.ceil().max(1.0);
        Self {
            words: say("reddit", "busy", &[("seconds", &whole.to_string())]),
            busy: Some(whole),
            left: (0.0, String::new()),
        }
    }
}

struct Kept {
    until: Instant,
    said: Value,
}

/// What one reader of the archive remembers.
#[derive(Default)]
pub struct Archive {
    /// By look-up: until when it is left alone, and the failure that is why ("" when it is busy).
    left_alone: Mutex<HashMap<&'static str, (Instant, String)>>,
    /// When the next request may start.
    next: Mutex<Option<Instant>>,
    posts: Mutex<Vec<(String, Kept)>>,
    comments: Mutex<Vec<(String, Kept)>>,
}

const POSTS: &str = "/posts/ids";
const COMMENTS: &str = "/comments/tree";

#[derive(Deserialize)]
struct Answer<T> {
    data: Vec<Item<T>>,
}

/// An object of the wanted kind, or anything else, which is passed over. Nothing is held on the way:
/// replies can be nested deeper than `serde_json` follows, and what is passed over has no such limit.
enum Item<T> {
    Object(T),
    Other,
}

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Item<T> {
    fn deserialize<D: Deserializer<'de>>(from: D) -> Result<Self, D::Error> {
        from.deserialize_any(Any(PhantomData))
    }
}

struct Any<T>(PhantomData<T>);

impl<'de, T: Deserialize<'de>> Visitor<'de> for Any<T> {
    type Value = Item<T>;

    fn expecting(&self, to: &mut fmt::Formatter<'_>) -> fmt::Result {
        to.write_str("any JSON")
    }

    fn visit_map<A: MapAccess<'de>>(self, map: A) -> Result<Item<T>, A::Error> {
        T::deserialize(MapAccessDeserializer::new(map)).map(Item::Object)
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut items: A) -> Result<Item<T>, A::Error> {
        while items.next_element::<IgnoredAny>()?.is_some() {}
        Ok(Item::Other)
    }

    fn visit_unit<E>(self) -> Result<Item<T>, E> {
        Ok(Item::Other)
    }

    fn visit_bool<E>(self, _: bool) -> Result<Item<T>, E> {
        Ok(Item::Other)
    }

    fn visit_i64<E>(self, _: i64) -> Result<Item<T>, E> {
        Ok(Item::Other)
    }

    fn visit_u64<E>(self, _: u64) -> Result<Item<T>, E> {
        Ok(Item::Other)
    }

    fn visit_f64<E>(self, _: f64) -> Result<Item<T>, E> {
        Ok(Item::Other)
    }

    fn visit_str<E>(self, _: &str) -> Result<Item<T>, E> {
        Ok(Item::Other)
    }
}

#[derive(Deserialize)]
struct Post {
    #[serde(default, deserialize_with = "any")]
    id: Value,
    #[serde(default, deserialize_with = "any")]
    subreddit: Value,
    #[serde(default, deserialize_with = "any")]
    title: Value,
    #[serde(default, deserialize_with = "any")]
    score: Value,
    #[serde(default, deserialize_with = "any")]
    num_comments: Value,
    #[serde(default, deserialize_with = "any")]
    selftext: Value,
}

struct Node {
    kind: Value,
    score: Value,
    body: Value,
}

fn any<'de, D: Deserializer<'de>>(from: D) -> Result<Value, D::Error> {
    Value::deserialize(from)
}

fn whole(value: &Value) -> i64 {
    value.as_i64().unwrap_or_default()
}

fn line(value: &Value) -> String {
    one_line(&words(Some(value)))
}

pub fn is_post(id: &str) -> bool {
    (1..=12).contains(&id.len())
        && id
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit())
}

pub fn is_subreddit(name: &str) -> bool {
    (2..=21).contains(&name.len())
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_')
}

fn lock<T>(of: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Archive {
    /// The archived posts among `ids`, each once.
    pub async fn posts(
        &self,
        client: &Client,
        ids: &[String],
        before: &Before,
    ) -> Result<Vec<Value>, Failed> {
        self.know(POSTS, before);
        let found = self.archived_posts(client, ids).await;
        found.map_err(|failed| self.with_what_is_left(POSTS, failed))
    }

    async fn archived_posts(&self, client: &Client, ids: &[String]) -> Result<Vec<Value>, Failed> {
        let mut wanted: Vec<&String> = Vec::new();
        for id in ids {
            if is_post(id) && !wanted.contains(&id) && wanted.len() < FACTS.limits.reddit_posts {
                wanted.push(id);
            }
        }
        let mut found: Vec<Value> = Vec::new();
        wanted.retain(|id| match remembered(&self.posts, id) {
            Some(post) => {
                found.push(post);
                false
            }
            None => true,
        });
        if wanted.is_empty() {
            return Ok(found);
        }
        let asked: Vec<&str> = wanted.iter().map(|id| id.as_str()).collect();
        let body = self
            .look_up(client, POSTS, &[("ids", asked.join(","))])
            .await?;
        let items = self.read::<Post>(POSTS, &body)?;
        for item in items {
            let (id, subreddit) = (words(Some(&item.id)), words(Some(&item.subreddit)));
            if !asked.contains(&id.as_str()) || !is_subreddit(&subreddit) {
                continue;
            }
            let post = json!({
                "id": id,
                "subreddit": subreddit,
                "title": line(&item.title),
                "score": whole(&item.score),
                "comments": whole(&item.num_comments),
                "body": line(&item.selftext),
            });
            remember(&self.posts, &id, &post);
            found.retain(|kept| kept["id"] != post["id"]);
            found.push(post);
        }
        Ok(found)
    }

    /// The `limit` best comments right under a post.
    pub async fn comments(
        &self,
        client: &Client,
        id: &str,
        limit: usize,
        before: &Before,
    ) -> Result<Vec<Value>, Failed> {
        self.know(COMMENTS, before);
        let found = self.best_comments(client, id, limit).await;
        found.map_err(|failed| self.with_what_is_left(COMMENTS, failed))
    }

    async fn best_comments(
        &self,
        client: &Client,
        id: &str,
        limit: usize,
    ) -> Result<Vec<Value>, Failed> {
        if !is_post(id) {
            return Ok(Vec::new());
        }
        let all = if let Some(kept) = remembered(&self.comments, id) {
            kept
        } else {
            let query = [
                ("link_id", id.to_owned()),
                ("limit", FACTS.limits.reddit_comments.to_string()),
            ];
            let body = self.look_up(client, COMMENTS, &query).await?;
            let mut comments: Vec<(i64, String)> = self
                .read::<Node>(COMMENTS, &body)?
                .iter()
                .filter(|node| node.kind == "t1")
                .map(|node| (whole(&node.score), line(&node.body)))
                .filter(|(_, body)| !matches!(body.as_str(), "" | "[deleted]" | "[removed]"))
                .collect();
            comments.sort_by_key(|(score, _)| std::cmp::Reverse(*score));
            let comments = comments
                .into_iter()
                .map(|(score, body)| json!({"score": score, "body": body}))
                .collect();
            let comments = Value::Array(comments);
            remember(&self.comments, id, &comments);
            comments
        };
        let mut all = all.as_array().cloned().unwrap_or_default();
        all.truncate(limit);
        Ok(all)
    }

    fn know(&self, path: &'static str, before: &Before) {
        let wait = |seconds: f64| seconds.clamp(0.0, FACTS.limits.reddit_busy_max_s);
        if before.left_alone.seconds > 0.0 {
            self.leave(
                path,
                wait(before.left_alone.seconds),
                &before.left_alone.why,
            );
        }
        if before.pause > 0.0 {
            self.push_back(seconds(wait(before.pause)));
        }
    }

    /// Seconds until the next request may start.
    pub fn pause(&self) -> f64 {
        let next = *lock(&self.next);
        next.map_or(0.0, |next| {
            next.saturating_duration_since(Instant::now()).as_secs_f64()
        })
    }

    fn with_what_is_left(&self, path: &str, mut failed: Failed) -> Failed {
        if let Some((until, why)) = lock(&self.left_alone).get(path) {
            let left = until.saturating_duration_since(Instant::now());
            failed.left = (left.as_secs_f64(), why.clone());
        }
        failed
    }

    fn read<T: serde::de::DeserializeOwned>(
        &self,
        path: &'static str,
        body: &[u8],
    ) -> Result<Vec<T>, Failed> {
        let answer: Option<Answer<T>> = service::json(body);
        let Some(answer) = answer else {
            let failed = Failed::because("unreadable");
            self.leave(path, FACTS.limits.reddit_busy_s, &failed.words);
            return Err(failed);
        };
        let items = answer.data.into_iter().filter_map(|item| match item {
            Item::Object(item) => Some(item),
            Item::Other => None,
        });
        Ok(items.collect())
    }

    /// Asks once, waiting a moment for an archive that is busy only for a moment.
    async fn look_up(
        &self,
        client: &Client,
        path: &'static str,
        query: &[(&str, String)],
    ) -> Result<Vec<u8>, Failed> {
        self.is_left_alone(path)?;
        let asked = self.ask(client, path, query).await;
        if let Err(failed) = &asked {
            match failed.busy {
                Some(wait) => self.leave(path, wait, ""),
                None => self.leave(path, FACTS.limits.reddit_busy_s, &failed.words),
            }
        }
        asked
    }

    fn is_left_alone(&self, path: &str) -> Result<(), Failed> {
        let left_alone = lock(&self.left_alone);
        let Some((until, why)) = left_alone.get(path) else {
            return Ok(());
        };
        let left = until.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Ok(());
        }
        if why.is_empty() {
            return Err(Failed::busy(left.as_secs_f64()));
        }
        let left = left.as_secs_f64().ceil().to_string();
        Err(Failed {
            words: say("reddit", "left_alone", &[("why", why), ("seconds", &left)]),
            ..Failed::because("down")
        })
    }

    async fn ask(
        &self,
        client: &Client,
        path: &'static str,
        query: &[(&str, String)],
    ) -> Result<Vec<u8>, Failed> {
        let limits = &FACTS.limits;
        self.pace().await;
        let mut answer = self.fetch(client, path, query).await?;
        if let Err(Some(wait)) = answer
            && wait <= limits.reddit_short_busy_s
        {
            // A wait of zero can mean that many callers are about to ask again together.
            let chance = u32::try_from(RandomState::new().hash_one(0) % 500).unwrap_or_default();
            let wait = wait.max(limits.reddit_gap_s + f64::from(chance) / 1000.0);
            if self.claim(path, wait) {
                sleep(seconds(wait)).await;
                self.push_back(seconds(limits.reddit_gap_s));
                answer = self.fetch(client, path, query).await?;
                if let Err(Some(wait)) = &mut answer {
                    *wait = wait.max(limits.reddit_busy_s);
                }
            }
        }
        answer.map_err(|wait| wait.map_or_else(|| Failed::because("down"), Failed::busy))
    }

    /// One request: the body, or how long a busy archive asks to wait.
    async fn fetch(
        &self,
        client: &Client,
        path: &str,
        query: &[(&str, String)],
    ) -> Result<Result<Vec<u8>, Option<f64>>, Failed> {
        let address = format!("{}{path}", FACTS.services.reddit);
        let limit = FACTS.limits.answer_bytes;
        let said = service::ask(client, &address, query, Manner::public(), limit)
            .await
            .map_err(|problem| match problem {
                Problem::Down => Failed::because("down"),
                Problem::TooLarge => Failed::because("large"),
            })?;
        self.note_what_is_left(&said.headers);
        match said.status {
            StatusCode::OK => Ok(Ok(said.body)),
            StatusCode::TOO_MANY_REQUESTS => Ok(Err(Some(asked_to_wait(&said.headers)))),
            other => Err(Failed {
                words: say("reddit", "error", &[("status", other.as_str())]),
                ..Failed::because("error")
            }),
        }
    }

    /// Takes on the short wait a look-up asks for, unless another caller already waits.
    fn claim(&self, path: &'static str, wait: f64) -> bool {
        let mut left_alone = lock(&self.left_alone);
        let now = Instant::now();
        if left_alone.get(path).is_some_and(|(until, _)| *until > now) {
            return false;
        }
        left_alone.insert(path, (now + seconds(wait), String::new()));
        true
    }

    fn leave(&self, path: &'static str, wait: f64, why: &str) {
        let until = Instant::now() + seconds(wait);
        let mut left_alone = lock(&self.left_alone);
        if left_alone.get(path).is_none_or(|(kept, _)| until > *kept) {
            left_alone.insert(path, (until, why.to_owned()));
        }
    }

    /// Waits until this request may start.
    async fn pace(&self) {
        let now = Instant::now();
        let at = {
            let mut next = lock(&self.next);
            let at = next.map_or(now, |next| next.max(now));
            *next = Some(at + seconds(FACTS.limits.reddit_gap_s));
            at
        };
        if at > now {
            sleep_until(at).await;
        }
    }

    fn push_back(&self, wait: Duration) {
        let at = Instant::now() + wait;
        let mut next = lock(&self.next);
        *next = Some(next.map_or(at, |next| next.max(at)));
    }

    /// Holds the next request back when the archive says that none is left until later.
    fn note_what_is_left(&self, headers: &HeaderMap) {
        let left = number(headers, "x-ratelimit-remaining").filter(|left| *left >= 0.0);
        let reset = number(headers, "x-ratelimit-reset").filter(|reset| *reset >= 0.0);
        if let (Some(left), Some(reset)) = (left, reset)
            && left < 1.0
        {
            self.push_back(seconds(reset.min(FACTS.limits.reddit_short_busy_s)));
        }
    }
}

impl<'de> Deserialize<'de> for Node {
    /// Reads a comment without its replies, which may be nested deeper than a reader follows.
    fn deserialize<D: Deserializer<'de>>(from: D) -> Result<Self, D::Error> {
        #[derive(Deserialize)]
        struct Raw {
            #[serde(default, deserialize_with = "any")]
            kind: Value,
            data: Option<Item<Data>>,
        }
        #[derive(Deserialize)]
        struct Data {
            #[serde(default, deserialize_with = "any")]
            score: Value,
            #[serde(default, deserialize_with = "any")]
            body: Value,
        }
        let raw = Raw::deserialize(from)?;
        let (score, body) = match raw.data {
            Some(Item::Object(data)) => (data.score, data.body),
            _ => (Value::Null, Value::Null),
        };
        Ok(Self {
            kind: raw.kind,
            score,
            body,
        })
    }
}

fn remembered(kept: &Mutex<Vec<(String, Kept)>>, id: &str) -> Option<Value> {
    let mut kept = lock(kept);
    let at = kept.iter().position(|(known, _)| known == id)?;
    if Instant::now() >= kept[at].1.until {
        kept.remove(at);
        return None;
    }
    Some(kept[at].1.said.clone())
}

fn remember(kept: &Mutex<Vec<(String, Kept)>>, id: &str, said: &Value) {
    let mut kept = lock(kept);
    kept.retain(|(known, _)| known != id);
    let until = Instant::now() + seconds(FACTS.limits.reddit_kept_s);
    let said = said.clone();
    kept.push((id.to_owned(), Kept { until, said }));
    if kept.len() > FACTS.limits.reddit_kept {
        kept.remove(0);
    }
}

fn number(headers: &HeaderMap, name: &str) -> Option<f64> {
    let value: f64 = text_of(headers, name).trim().parse().ok()?;
    value.is_finite().then_some(value)
}

/// How long a 429 asks to wait: its reset or its Retry-After, which may be a date.
fn asked_to_wait(headers: &HeaderMap) -> f64 {
    let date = || {
        let date = text_of(headers, "retry-after");
        let date = date.trim();
        if date.parse::<f64>().is_ok() {
            return None;
        }
        let until = jiff::fmt::rfc2822::parse(date).ok()?.timestamp();
        let now = SystemTime::now()
            .duration_since(SystemTime::UNIX_EPOCH)
            .ok()?;
        Some((until.as_duration().as_secs_f64() - now.as_secs_f64()).max(0.0))
    };
    let waits = [
        number(headers, "x-ratelimit-reset"),
        number(headers, "retry-after"),
        date(),
    ];
    let limits = &FACTS.limits;
    let waits = waits.into_iter().flatten().filter(|wait| *wait >= 0.0);
    waits
        .map(|wait| wait.min(limits.reddit_busy_max_s))
        .reduce(f64::max)
        .unwrap_or(limits.reddit_busy_s)
}
