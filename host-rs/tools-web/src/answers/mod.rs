//! What a look-up answers, whole: which results and pages are looked at, which words of them are
//! given, how the answer is worded, and what the conversation remembers of it.
//!
//! [`Conversation::call`] answers `web_search`, `web_read`, `reddit_search`, `reddit_read`,
//! `image_search`, `see_pictures` and `show_image`. What this program has no part for is asked of the
//! caller, a [`World`]: the words of a page, the browser, the memories, and where a page may send a
//! read on. Everything that a site wrote is marked as from the web, a failure's words too.

mod pictures;
mod reddit;
mod search;

use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use jarvis_outgoing::{Known, search_refusal};
use jiff::Timestamp;
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::Value;
use tokio::{task::JoinSet, time::Instant};

use crate::{
    Web,
    archive::{self, Archive},
    client::{Client, Kept},
    facts::{plain, say},
    found::{Found, Numbered, Record},
    page::Cookies,
    reading::{Kind, Page, Source, Unread},
    search as service,
    text::strip,
    wire::Later,
    zonetimes::{self, Here},
};

/// What only the caller can do or knows.
pub trait World: Send + Sync {
    /// The words and pictures of a page.
    fn page(&self, source: Source) -> Later<'_, Result<Page, Unread>>;
    /// The page as the browser reads it. Asked only when `Setting::browses`.
    fn browse<'a>(&'a self, address: &'a str) -> Later<'a, Result<Page, Unread>>;
    /// For each address that no call named, why it may not be reached, or "". Asked only when
    /// `Setting::asks`.
    fn reaches<'a>(&'a self, addresses: &'a [String]) -> Later<'a, Vec<String>>;
    /// Kept memories that share words with a query. Without an answer the query does not go out.
    fn memories<'a>(&'a self, query: &'a str) -> Later<'a, Option<Vec<String>>>;
    /// Shows the model a picture: its place among those of the call, its name, and whether it is seen
    /// at full size. The width and height it is seen at, or why it is not.
    fn see(&self, picture: Seen) -> Later<'_, Result<(u64, u64), String>>;
    /// Shows the user a picture under its title.
    fn show<'a>(&'a self, title: &'a str, source: Source) -> Later<'a, Result<Shown, NotShown>>;
}

pub struct Seen {
    pub number: usize,
    pub name: String,
    pub at_full_size: bool,
    pub source: Source,
}

/// A picture that the user sees.
#[derive(Debug, Deserialize)]
pub struct Shown {
    pub path: String,
    pub width: u64,
    pub height: u64,
}

#[derive(Debug)]
pub enum NotShown {
    /// It is no picture that can be shown. Another copy of it may be.
    Unfit(String),
    /// A site that the caller had to ask did not give it.
    Unfetched(String),
    /// It could not be kept on this computer.
    Unkept(String),
}

/// What the owner set, what the channel offers, and what is known of the request. A caller has to say all
/// of it: what it leaves out could be a check.
#[derive(Clone, Debug, Default, Deserialize)]
pub struct Setting {
    /// Microseconds since 1970, and the seconds the user's clock is ahead of UTC.
    pub now: i64,
    pub ahead: i32,
    pub twelve_hour: bool,
    /// Seconds on a clock that counts while the computer sleeps.
    pub uptime: f64,
    /// Where the search service is.
    pub service: String,
    pub results: usize,
    /// The characters of a page that are given at once.
    pub page_chars: usize,
    /// How many of a search's first results are read ahead, and how many it reads when it does not say.
    pub read_ahead: usize,
    pub read_first: i64,
    pub comments: usize,
    /// Whether a verification screen in the place of a page is told apart.
    pub checks_sources: bool,
    /// Whether this conversation is the one the user is in, which knows what they gave.
    pub knows_given: bool,
    /// Whether the model is offered the browser, and whether a page that gives nothing is read in it.
    pub offers_browser: bool,
    pub browses: bool,
    /// Whether the caller says where a page may send a read on.
    pub asks: bool,
    /// Whether text from outside is in the request or the conversation it remembers.
    pub outside: bool,
    /// The user's own words of the request, and their details as they set them.
    pub words: String,
    /// Whether those words are the user's at all: a scheduled request has the model's.
    pub hears: bool,
    pub mine: Vec<String>,
}

/// An answer for the model.
#[derive(Debug, Default, Serialize)]
pub struct Said {
    pub text: String,
    /// Whether it holds someone else's words.
    pub from_web: bool,
    /// Jarvis's own word on it.
    pub note: String,
    /// The file of a picture that is shown with it, and its caption.
    #[serde(skip_serializing_if = "String::is_empty")]
    pub picture: String,
    #[serde(skip_serializing_if = "String::is_empty")]
    pub caption: String,
}

impl Said {
    fn own(name: &str) -> Self {
        Self {
            text: plain("answers", name).into(),
            ..Self::default()
        }
    }

    fn of_the_web(text: String, note: String) -> Self {
        Self {
            text,
            note,
            from_web: true,
            ..Self::default()
        }
    }
}

/// What a failure came from.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Cause {
    #[default]
    None,
    /// Nothing was sent, as it may not be.
    NotSent,
    Challenge,
    NoText,
    /// With the status of the site's answer, or 0.
    Page(u16),
    Search,
    Reddit,
    /// The seconds the archive asks to be left alone.
    Busy(u64),
    /// The archive has no such thread.
    NoThread,
}

/// Why a call gave nothing, for the model.
#[derive(Debug, Default, Serialize)]
pub struct Failure {
    pub text: String,
    pub from_web: bool,
    pub note: String,
    /// It was refused, not tried: "blocked" by the filters, or "" by the rules of what may go out.
    pub refused: Option<&'static str>,
    pub cause: Cause,
}

impl Failure {
    fn own(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            ..Self::default()
        }
    }

    fn refused(text: String) -> Self {
        Self {
            refused: Some(""),
            ..Self::own(text)
        }
    }

    fn not_sent(text: String) -> Self {
        Self {
            refused: Some("blocked"),
            cause: Cause::NotSent,
            ..Self::own(text)
        }
    }

    /// A search that did not answer. The names of its engines and their reasons are outside text.
    fn search(failed: service::Failed) -> Self {
        let whole = if failed.outside {
            Self {
                from_web: true,
                note: no_retry().into(),
                ..Self::own(failed.words)
            }
        } else {
            Self::own(format!("{}. {}", failed.words, no_retry()))
        };
        Self {
            cause: Cause::Search,
            ..whole
        }
    }
}

fn no_retry() -> &'static str {
    plain("step", "no_retry")
}

impl From<&Unread> for Cause {
    fn from(why: &Unread) -> Self {
        match why.kind {
            Kind::Failed => Self::Page(why.status),
            Kind::NoText => Self::NoText,
            Kind::Challenge => Self::Challenge,
            Kind::NotSent => Self::NotSent,
        }
    }
}

impl From<&archive::Failed> for Cause {
    #[expect(
        clippy::cast_possible_truncation,
        clippy::cast_sign_loss,
        reason = "whole seconds, a few minutes at most"
    )]
    fn from(failed: &archive::Failed) -> Self {
        failed
            .busy
            .map_or(Self::Reddit, |seconds| Self::Busy(seconds as u64))
    }
}

/// A call's answer, with what goes on after it.
pub struct Answered {
    pub said: Result<Said, Failure>,
    /// Which search engines answered and which did not, for each search, by name only.
    pub engines: Vec<Value>,
    /// Pages that are still read ahead. Dropped, they are given up.
    pub reads: JoinSet<()>,
}

/// One conversation: its links, its cookies and connections, and what it read of Reddit.
#[derive(Default)]
pub struct Conversation {
    found: Mutex<Found>,
    pub(crate) cookies: Cookies,
    kept: Kept,
    archive: Archive,
}

/// The seven tools.
pub fn knows(name: &str) -> bool {
    const ALL: [&str; 7] = [
        "web_search",
        "web_read",
        "reddit_search",
        "reddit_read",
        "image_search",
        "see_pictures",
        "show_image",
    ];
    ALL.contains(&name)
}

fn read<T: DeserializeOwned>(args: &Value) -> Result<T, crate::Unknown> {
    T::deserialize(args).map_err(|_| crate::Unknown)
}

/// A result or a post named by the number a search gave it, by itself, or both.
#[derive(Default, Deserialize)]
#[serde(default)]
struct Named {
    result: Option<u64>,
    url: String,
    post_id: String,
}

impl Conversation {
    /// Goes on with a record whose keeper has seen its changes up to `seen`.
    pub fn new(record: Record, seen: u64) -> Self {
        Self {
            found: Mutex::new(Found::new(record, seen)),
            ..Self::default()
        }
    }

    pub fn found(&self) -> MutexGuard<'_, Found> {
        self.found.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn work(self: &Arc<Self>, web: &Web, setting: Setting, world: Arc<dyn World>) -> Work {
        Work {
            of: self.clone(),
            client: web.client.keeping(&self.kept),
            world,
            set: Arc::new(setting),
            began: Instant::now(),
            aside: Arc::default(),
        }
    }

    /// Answers one call.
    pub async fn call(
        self: &Arc<Self>,
        web: &Web,
        name: &str,
        args: &Value,
        setting: Setting,
        world: Arc<dyn World>,
    ) -> Result<Answered, crate::Unknown> {
        let work = self.work(web, setting, world);
        let said = match name {
            "web_search" => work.web_search(read(args)?).await,
            "web_read" => work.web_read(read(args)?).await,
            "reddit_search" => work.reddit_search(read(args)?).await,
            "reddit_read" => work.reddit_read(&read(args)?).await,
            "image_search" => work.image_search(read(args)?).await,
            "see_pictures" => work.see_pictures(read(args)?).await,
            "show_image" => work.show_image(read(args)?).await,
            _ => return Err(crate::Unknown),
        };
        let aside = std::mem::take(&mut *lock(&work.aside));
        Ok(Answered {
            said,
            engines: aside.engines,
            reads: aside.reads,
        })
    }

    /// The address that a call names by a result's number or by itself, checked and remembered, for a
    /// tool that opens it elsewhere.
    pub fn address(&self, args: &Value, setting: &Setting) -> Result<String, Failure> {
        let named: Named = read(args).unwrap_or_default();
        let address = self.named(&named, true)?;
        self.admit(&address, setting)
    }

    /// The address to open for `address`. One that the model put together is refused when it holds a
    /// secret.
    pub fn admit(&self, address: &str, setting: &Setting) -> Result<String, Failure> {
        let mut found = self.found();
        let address = if setting.knows_given {
            if setting.hears {
                found.hear(&setting.words);
            }
            found.checked(address).map_err(Failure::refused)?
        } else {
            address.to_owned()
        };
        if setting.checks_sources && found.is_challenged(&address) {
            return Err(Failure {
                from_web: true,
                cause: Cause::Challenge,
                ..Failure::own(plain("answers", "challenge"))
            });
        }
        Ok(found.named(address))
    }

    /// What a call names. Both may be given when the number stands for the very thing: a model often
    /// writes the address beside it.
    fn named(&self, named: &Named, is_page: bool) -> Result<String, Failure> {
        let (key, search, kind) = if is_page {
            ("url", "web_search", "page")
        } else {
            ("post_id", "reddit_search", "thread")
        };
        let written = strip(if is_page { &named.url } else { &named.post_id });
        let Some(number) = named.result else {
            if written.is_empty() {
                let with = [("search", search), ("key", key)];
                return Err(Failure::own(say("answers", "neither", &with)));
            }
            return Ok(written.to_owned());
        };
        let found = self.found();
        let listed: &Numbered = if is_page {
            found.listed()
        } else {
            found.listed_posts()
        };
        let shown = number.to_string();
        let number = ("number", &*shown);
        if let Some(item) = listed.get(named.result.unwrap_or_default()) {
            let same = |text: &str| {
                if is_page {
                    jarvis_outgoing::canonical(text, false)
                } else {
                    text.to_lowercase()
                }
            };
            if !written.is_empty() && same(written) != same(item) {
                let with = [number, ("kind", kind)];
                return Err(Failure::own(say("answers", "another", &with)));
            }
            return Ok(item.to_owned());
        }
        Err(Failure::own(match listed.span() {
            None => say("answers", "no_result", &[number, ("search", search)]),
            Some((first, last)) => {
                let (first, last) = (first.to_string(), last.to_string());
                let with = [number, ("first", &*first), ("last", &*last)];
                say("answers", "kept_results", &with)
            }
        }))
    }
}

fn lock<T>(of: &Mutex<T>) -> MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

/// What comes of a call beside its answer.
#[derive(Default)]
struct Aside {
    engines: Vec<Value>,
    reads: JoinSet<()>,
}

/// One call at work. A page that is read ahead goes on with a copy.
#[derive(Clone)]
pub(crate) struct Work {
    pub of: Arc<Conversation>,
    pub client: Client,
    pub world: Arc<dyn World>,
    pub set: Arc<Setting>,
    began: Instant,
    aside: Arc<Mutex<Aside>>,
}

impl Work {
    pub fn found(&self) -> MutexGuard<'_, Found> {
        self.of.found()
    }

    pub fn uptime(&self) -> f64 {
        self.set.uptime + self.began.elapsed().as_secs_f64()
    }

    /// Why one of these addresses, which no call named, may not be reached.
    pub async fn why_not(&self, addresses: &[String]) -> Option<String> {
        if !self.set.asks || addresses.is_empty() {
            return None;
        }
        let whys = self.world.reaches(addresses).await;
        whys.into_iter().find(|why| !why.is_empty())
    }

    /// Refuses a query that the search engines may not be sent.
    async fn may_send(&self, query: &str) -> Result<(), Failure> {
        let set = &self.set;
        let kept = if set.outside {
            let kept = self.world.memories(query).await;
            kept.ok_or_else(|| Failure {
                cause: Cause::Search,
                ..Failure::own(format!("{}. {}", plain("search", "down"), no_retry()))
            })?
        } else {
            Vec::new()
        };
        let known = Known {
            outside: set.outside,
            mine: &set.mine,
            kept: &kept,
            said: &set.words,
        };
        search_refusal(query, &known).map_or(Ok(()), |why| Err(Failure::refused(why)))
    }

    /// Notes the engines of a search that ended, however it did.
    fn engines(&self, engines: &Value) {
        if !engines.is_null() {
            lock(&self.aside).engines.push(engines.clone());
        }
    }

    fn searched<T>(
        &self,
        found: Result<T, service::Failed>,
        engines: fn(&T) -> &Value,
    ) -> Result<T, Failure> {
        match found {
            Ok(found) => {
                self.engines(engines(&found));
                Ok(found)
            }
            Err(failed) => {
                self.engines(failed.engines.as_ref().unwrap_or(&Value::Null));
                Err(Failure::search(failed))
            }
        }
    }

    /// `note` with what the zone times in `text` are on the user's clock, if any.
    fn with_times(&self, note: &str, text: &str) -> String {
        let now = self.set.now + i64::try_from(self.began.elapsed().as_micros()).unwrap_or(0);
        let here = Here {
            now: Timestamp::from_microsecond(now).unwrap_or_default(),
            ahead: self.set.ahead,
            twelve_hour: self.set.twelve_hour,
        };
        let times = zonetimes::note(text, here);
        let parts = [note, &times].into_iter().filter(|it| !it.is_empty());
        parts.collect::<Vec<_>>().join(" ")
    }
}

/// `text` as one line of at most `limit` characters, cut between words.
fn brief(text: &str, limit: usize) -> String {
    let line = crate::text::one_line(text);
    let cut = crate::text::start(&line, limit);
    if cut.len() == line.len() {
        return line;
    }
    cut.rsplit_once(' ')
        .map_or(cut, |(words, _)| words)
        .to_owned()
}

#[cfg(test)]
mod tests {
    #![expect(clippy::unwrap_used, reason = "a test stops at what is wrong")]

    use std::{
        io,
        net::{IpAddr, SocketAddr},
    };

    use serde_json::json;

    use super::*;
    use crate::wire::{Opened, Secure, Wire};

    /// Has no answer to anything, and counts what goes out.
    #[derive(Default)]
    struct Silent(Mutex<usize>);

    impl Wire for Silent {
        fn resolve<'a>(&'a self, _: &'a str, _: u16) -> Later<'a, io::Result<Vec<IpAddr>>> {
            *lock(&self.0) += 1;
            Box::pin(async { Err(io::ErrorKind::Other.into()) })
        }

        fn open<'a>(
            &'a self,
            _: SocketAddr,
            _: Option<Secure<'a>>,
        ) -> Later<'a, io::Result<Opened>> {
            *lock(&self.0) += 1;
            Box::pin(async { Err(io::ErrorKind::Other.into()) })
        }
    }

    impl World for Silent {
        fn page(&self, _: Source) -> Later<'_, Result<Page, Unread>> {
            Box::pin(async { Err(crate::reading::no_text()) })
        }

        fn browse<'a>(&'a self, _: &'a str) -> Later<'a, Result<Page, Unread>> {
            Box::pin(async { Err(crate::reading::no_text()) })
        }

        fn reaches<'a>(&'a self, _: &'a [String]) -> Later<'a, Vec<String>> {
            Box::pin(async { Vec::new() })
        }

        fn memories<'a>(&'a self, _: &'a str) -> Later<'a, Option<Vec<String>>> {
            Box::pin(async { None })
        }

        fn see(&self, _: Seen) -> Later<'_, Result<(u64, u64), String>> {
            Box::pin(async { Err(String::new()) })
        }

        fn show<'a>(&'a self, _: &'a str, _: Source) -> Later<'a, Result<Shown, NotShown>> {
            Box::pin(async { Err(NotShown::Unfit(String::new())) })
        }
    }

    #[tokio::test]
    async fn a_search_goes_out_only_once_the_memories_are_known() {
        for (outside, sends) in [(true, false), (false, true)] {
            let wire = Arc::new(Silent::default());
            let web = Web::new(wire.clone(), "/nonexistent");
            let setting = Setting {
                service: "http://127.0.0.1:1".into(),
                results: 1,
                outside,
                ..Setting::default()
            };
            let args = json!({"query": "kettle"});
            for name in ["web_search", "image_search", "reddit_search"] {
                let answered = Arc::new(Conversation::default())
                    .call(
                        &web,
                        name,
                        &args,
                        setting.clone(),
                        Arc::new(Silent::default()),
                    )
                    .await;
                let failed = answered.unwrap().said.unwrap_err();
                assert_eq!(failed.cause, Cause::Search);
            }
            assert_eq!(*lock(&wire.0) > 0, sends);
        }
    }

    #[test]
    fn a_setting_that_does_not_say_all_is_none() {
        let mut all = json!({
            "now": 0, "ahead": 0, "twelve_hour": false, "uptime": 0.0, "service": "", "results": 1,
            "page_chars": 1, "read_ahead": 0, "read_first": 0, "comments": 1, "checks_sources": true,
            "knows_given": true, "offers_browser": false, "browses": false, "asks": true,
            "outside": true, "words": "", "hears": false, "mine": [],
        });
        assert!(Setting::deserialize(&all).is_ok());
        for check in ["asks", "knows_given", "checks_sources", "outside", "mine"] {
            let value = all.as_object_mut().and_then(|all| all.remove(check));
            assert!(Setting::deserialize(&all).is_err(), "{check}");
            all[check] = value.into();
        }
    }
}
