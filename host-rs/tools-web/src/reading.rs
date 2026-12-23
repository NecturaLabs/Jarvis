//! Reading one page in a conversation: whether its site may be asked, what came of an earlier read, and
//! the browser when a plain read gives nothing.

use std::{
    collections::HashSet,
    sync::{Mutex, PoisonError},
    time::Duration,
};

use http::StatusCode;
use jarvis_system::names::folded;
use tokio::time::timeout;

use crate::{
    address::{Target, one_site},
    answers::Work,
    facts::{FACTS, plain, say, seconds},
    page::{self, Ask, Failed, Fetched, Gate},
    text::one_line,
    wire::Later,
};
use std::sync::Arc;

/// A page's words, all of them someone else's.
#[derive(Clone, Debug, Default)]
pub struct Page {
    /// Where the last redirect led.
    pub address: String,
    pub title: String,
    pub text: String,
    /// The page's own picture, or "".
    pub image: String,
    /// The pictures it shows, each with the words that stand for it.
    pub images: Vec<(String, String)>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    Failed,
    /// It was read but holds no text: it is built by scripts, or is a video.
    NoText,
    /// A verification screen stood in its place.
    Challenge,
    /// Nothing was sent, as it may not be.
    NotSent,
}

/// Why a page was not read, in words for the model.
#[derive(Clone, Debug)]
pub struct Unread {
    pub words: String,
    /// The site's answer, or 0 when it gave none.
    pub status: u16,
    /// Who gave it, after any redirect, or "".
    pub address: String,
    pub kind: Kind,
}

impl Unread {
    fn because(words: impl Into<String>, kind: Kind) -> Self {
        Self {
            words: words.into(),
            status: 0,
            address: String::new(),
            kind,
        }
    }

    fn earlier(address: &str) -> Self {
        Self {
            status: StatusCode::FORBIDDEN.as_u16(),
            address: address.into(),
            ..Self::because(plain("page", "refused_earlier"), Kind::Failed)
        }
    }

    fn challenge(address: &str) -> Self {
        Self {
            address: address.into(),
            ..Self::because(plain("answers", "challenge"), Kind::Challenge)
        }
    }

    pub fn is_refused(&self) -> bool {
        self.status == StatusCode::FORBIDDEN.as_u16()
    }

    pub fn is_challenge(&self) -> bool {
        self.kind == Kind::Challenge
    }

    pub fn has_no_text(&self) -> bool {
        matches!(self.kind, Kind::NoText | Kind::Challenge)
    }

    /// Whether the browser may do better: the page has no text, or its site refused (as the owner
    /// chose), or it answered 202 with no page, which holds a client back until it is checked.
    fn is_for_the_browser(&self) -> bool {
        let accepted = self.status == StatusCode::ACCEPTED.as_u16();
        self.kind != Kind::Challenge && (self.has_no_text() || self.is_refused() || accepted)
    }
}

impl From<Failed> for Unread {
    fn from(failed: Failed) -> Self {
        Self {
            status: failed.status,
            address: failed.address,
            ..Self::because(failed.words, Kind::Failed)
        }
    }
}

/// What was fetched, or the address of a site that speaks only TLS which this program does not know, for
/// whoever keeps the conversation to fetch.
pub enum Source {
    Here(Fetched),
    Elsewhere(String),
}

/// Whether the page is a verification screen: by its title and what it asks for, both.
fn is_challenge(page: &Page) -> bool {
    let line = |text: &str| one_line(&folded(text));
    let title = line(&page.title);
    let title = title.trim_end_matches(['.', '…']);
    let has = |words: &str| line(&page.text).contains(words);
    match title {
        "client challenge" => has("couldn't load") && has("disable any ad blockers"),
        "just a moment" | "security verification" | "verify you are human" => {
            has("verifying you are human") || has("enable javascript and cookies to continue")
        }
        "attention required! | cloudflare" => {
            has("you have been blocked") && has("cloudflare ray id")
        }
        _ => false,
    }
}

/// Asked before a read follows a redirect: whether the site refused earlier, and whether the read may
/// go on to a site that nobody named.
struct Follows<'a> {
    work: &'a Work,
    picture: bool,
    sites: Mutex<HashSet<String>>,
    /// Where the read has got to.
    at: Mutex<String>,
    why_not: Mutex<Option<Unread>>,
}

fn lock<T>(of: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    of.lock().unwrap_or_else(PoisonError::into_inner)
}

impl Follows<'_> {
    async fn check(&self, address: &str) -> Result<(), Unread> {
        {
            let found = self.work.found();
            if !self.picture && self.work.set.checks_sources && found.is_challenged(address) {
                return Err(Unread::challenge(address));
            }
            if found.is_blocked(address) {
                return Err(Unread::earlier(address));
            }
        }
        let site = one_site(address);
        if !site.is_empty() && lock(&self.sites).contains(&site) {
            return Ok(());
        }
        if let Some(why) = self.work.why_not(&[address.to_owned()]).await {
            return Err(Unread::because(why, Kind::NotSent));
        }
        lock(&self.sites).insert(site);
        Ok(())
    }
}

impl Gate for Follows<'_> {
    fn may_open<'a>(&'a self, address: &'a str) -> Later<'a, bool> {
        Box::pin(async move {
            let checked = self.check(address).await;
            address.clone_into(&mut lock(&self.at));
            let may = checked.is_ok();
            *lock(&self.why_not) = checked.err();
            may
        })
    }
}

impl Work {
    /// Fetches the page or picture at `address`, unless its site refused before.
    pub(crate) async fn fetch(&self, address: &str, picture: bool) -> Result<Source, Unread> {
        Target::read(address).map_err(|why| Unread::because(plain("page", why), Kind::Failed))?;
        let follows = Follows {
            work: self,
            picture,
            sites: Mutex::new([one_site(address)].into()),
            at: Mutex::new(address.to_owned()),
            why_not: Mutex::default(),
        };
        follows.check(address).await?;
        let most = &FACTS.answers;
        let ask = Ask {
            address,
            picture,
            // One byte more than may be shown, so that a larger picture can be told apart.
            limit: if picture {
                most.picture_bytes + 1
            } else {
                most.page_bytes
            },
        };
        let fetched = page::fetch(&self.client, &self.of.cookies, ask, &follows).await;
        match fetched {
            Ok(fetched) if picture && fetched.data.len() > most.picture_bytes => {
                Err(Unread::because(plain("answers", "too_big"), Kind::Failed))
            }
            Ok(fetched) => Ok(Source::Here(fetched)),
            Err(failed) if failed.no_shared_tls => {
                Ok(Source::Elsewhere(std::mem::take(&mut *lock(&follows.at))))
            }
            Err(failed) => Err(lock(&follows.why_not).take().unwrap_or(failed.into())),
        }
    }

    /// The page as it stands, unless a verification screen stands in its place.
    fn source(&self, page: Page) -> Result<Page, Unread> {
        if self.set.checks_sources && is_challenge(&page) {
            return Err(Unread::challenge(&page.address));
        }
        Ok(page)
    }

    /// Reads a page anew, and remembers it or that it failed.
    pub(crate) async fn read_anew(&self, address: &str) -> Result<Arc<Page>, Unread> {
        let read = async {
            let source = self.fetch(address, false).await?;
            self.source(self.world.page(source).await?)
        };
        match read.await {
            Ok(page) => Ok(self.keep(address, page)),
            Err(why) => {
                self.found().failed(address, &why);
                Err(why)
            }
        }
    }

    fn keep(&self, address: &str, page: Page) -> Arc<Page> {
        let page = Arc::new(page);
        self.found().keep(address, page.clone(), self.uptime());
        page
    }

    /// The page, when it was read lately or is being read ahead: that is waited for, for as long as
    /// `wait`. The failure when one that would not be tried again failed.
    pub(crate) async fn read_already(
        &self,
        address: &str,
        wait: Duration,
    ) -> Result<Option<Arc<Page>>, Unread> {
        let ahead = {
            let mut found = self.found();
            if found.is_challenged(address) {
                return Err(Unread::challenge(address));
            }
            if let Some(page) = found.kept(address, self.uptime()) {
                return Ok(Some(page));
            }
            found.ahead(address)
        };
        let Some(ahead) = ahead else {
            return Ok(None);
        };
        let mut done = ahead.done.subscribe();
        if !*done.borrow() && timeout(wait, done.wait_for(|done| *done)).await.is_err() {
            return Ok(None);
        }
        if let Some(why) = ahead.error.get() {
            return Err(why.clone());
        }
        Ok(self.found().kept(address, self.uptime()))
    }

    async fn fetched(&self, address: &str) -> Result<Arc<Page>, Unread> {
        let wait = seconds(FACTS.answers.ahead_wait_s);
        if let Some(page) = self.read_already(address, wait).await? {
            return Ok(page);
        }
        if self.found().is_blocked(address) {
            return Err(Unread {
                address: String::new(),
                ..Unread::earlier(address)
            });
        }
        self.read_anew(address).await
    }

    /// The page at `address`, through the browser when a plain read could not and the channel has one.
    /// When that fails too, the plain read's failure stands.
    pub(crate) async fn page(&self, address: &str) -> Result<Arc<Page>, Unread> {
        let failed = match self.fetched(address).await {
            Ok(page) => return Ok(page),
            Err(failed) => failed,
        };
        if !self.set.browses || !failed.is_for_the_browser() {
            return Err(failed);
        }
        if !self.found().may_browse(address) {
            return Err(failed);
        }
        let page = match self
            .world
            .browse(address)
            .await
            .and_then(|it| self.source(it))
        {
            Ok(page) => page,
            Err(why) if why.is_challenge() => {
                self.found().failed(address, &why);
                return Err(why);
            }
            Err(why) => {
                if why.is_refused() {
                    self.found().browser_refused(address);
                }
                return Err(failed);
            }
        };
        let (from, to) = (one_site(address), one_site(&page.address));
        if (to.is_empty() || from != to)
            && let Some(why) = self.why_not(std::slice::from_ref(&page.address)).await
        {
            return Err(Unread::because(why, Kind::NotSent));
        }
        Ok(self.keep(address, page))
    }
}

/// Says of a page that holds no text that it does not.
pub fn no_text() -> Unread {
    Unread::because(say("answers", "no_text", &[]), Kind::NoText)
}
