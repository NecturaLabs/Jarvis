//! What a conversation's look-ups found: the numbered results, what each search said of them, the
//! pages that were read, the sites and pages that failed, and the addresses it was given.
//!
//! `Record` is all of it but the pages' words, as whoever started the conversation keeps it. It is
//! read and written by `web/found.py`, too.

use std::{collections::VecDeque, sync::Arc};

use jarvis_outgoing::{Given, canonical, refusal, spelled};
use serde::{Deserialize, Serialize};
use tokio::sync::watch;

use crate::{
    address::{is_one_word, site_of},
    facts::FACTS,
    reading::{Page, Unread},
};

/// A row with its name, the oldest first.
type Rows<K, V> = VecDeque<(K, V)>;

fn trim<T>(rows: &mut VecDeque<T>) {
    let most = FACTS.answers.remembered;
    rows.drain(..rows.len().saturating_sub(most));
}

fn of<'a, K: PartialEq<Q>, Q: ?Sized, V>(rows: &'a Rows<K, V>, name: &Q) -> Option<&'a V> {
    rows.iter()
        .find(|(known, _)| *known == *name)
        .map(|(_, row)| row)
}

/// Puts a row at the end, and takes away one of the same name.
fn put<K: PartialEq, V>(rows: &mut Rows<K, V>, name: K, row: V) {
    rows.retain(|(known, _)| *known != name);
    rows.push_back((name, row));
    trim(rows);
}

/// Adds what is new at the end.
fn note(seen: &mut VecDeque<String>, item: &str) {
    if !seen.iter().any(|known| known == item) {
        seen.push_back(item.to_owned());
        trim(seen);
    }
}

/// Puts an item at the end, where the newest are.
fn renew(seen: &mut VecDeque<String>, item: &str) {
    seen.retain(|known| known != item);
    seen.push_back(item.to_owned());
    trim(seen);
}

fn has(seen: &VecDeque<String>, item: &str) -> bool {
    seen.iter().any(|known| known == item)
}

/// What searches listed, each under a number that no other result of the conversation has, not even
/// after it was forgotten: the words the model remembers still show it.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct Numbered {
    last: u64,
    items: Rows<u64, String>,
}

impl Numbered {
    /// Keeps `items` under the next numbers. The number of the first one.
    pub fn add<'a>(&mut self, items: impl IntoIterator<Item = &'a str>) -> u64 {
        let first = self.last + 1;
        for item in items {
            self.last += 1;
            self.items.push_back((self.last, item.to_owned()));
        }
        trim(&mut self.items);
        first
    }

    pub fn get(&self, number: u64) -> Option<&str> {
        of(&self.items, &number).map(String::as_str)
    }

    /// The first and the last number that is kept.
    pub fn span(&self) -> Option<(u64, u64)> {
        let numbers = self.items.iter().map(|(number, _)| *number);
        Some((numbers.clone().min()?, numbers.max()?))
    }

    fn holds(&self, item: &str) -> bool {
        self.items.iter().any(|(_, known)| known == item)
    }
}

/// A result as a search listed it: someone else's title and snippet. Those of one search share the
/// number of its first.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
pub struct Listing {
    pub search: u64,
    pub number: u64,
    pub url: String,
    pub title: String,
    pub snippet: String,
    /// What the search that listed it asked for.
    pub query: String,
}

/// A picture that a search or a page named.
#[derive(Clone, Debug, Default, Deserialize, PartialEq, Serialize)]
#[serde(default)]
pub struct Image {
    pub title: String,
    pub image_url: String,
    pub page_url: String,
    pub width: u64,
    pub height: u64,
    pub thumbnail_url: String,
}

impl Image {
    pub fn at(title: &str, image: &str, page: &str) -> Self {
        Self {
            title: title.into(),
            image_url: image.into(),
            page_url: page.into(),
            ..Self::default()
        }
    }

    /// Where its bytes may be, the best first.
    pub fn addresses(&self) -> Vec<&str> {
        let small = Some(&*self.thumbnail_url);
        let small = small.filter(|it| !it.is_empty() && *it != self.image_url);
        std::iter::once(&*self.image_url).chain(small).collect()
    }

    /// The page it is on, else its own address.
    pub fn place(&self) -> &str {
        if self.page_url.is_empty() {
            &self.image_url
        } else {
            &self.page_url
        }
    }
}

/// What is kept of a conversation outside this program.
#[derive(Clone, Debug, Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
pub struct Record {
    /// Addresses that the user, a search, a page, a file or a command gave, as digests.
    given: Vec<String>,
    /// Whether text of the web is in it.
    web: bool,
    /// Addresses named so far, the model's own too.
    urls: VecDeque<String>,
    posts: VecDeque<String>,
    /// What a search listed for each post: "r/<subreddit>: <title>".
    post_heads: Rows<String, String>,
    listed: Numbered,
    listed_posts: Numbered,
    listings: VecDeque<Listing>,
    /// Sites that answered 403, and pages that did or had no text: neither is tried again.
    blocked: VecDeque<String>,
    unreadable: VecDeque<String>,
    /// Pages that a verification screen stood in the place of.
    challenges: VecDeque<String>,
    /// Pages the browser was asked for, and sites that refused it too.
    browsed: VecDeque<String>,
    browser_blocked: VecDeque<String>,
    images: Rows<String, Image>,
    image_number: u64,
    /// The pictures that a search listed. A page names any address it likes.
    searched: VecDeque<String>,
}

/// A page that is read ahead: true once it is read or failed, and the failure that stands.
pub struct Ahead {
    pub done: watch::Sender<bool>,
    pub error: std::sync::OnceLock<Unread>,
}

/// The links of one conversation, and the pages it read lately.
#[derive(Default)]
pub struct Found {
    record: Record,
    given: Given,
    /// With when each was read.
    read: VecDeque<(String, f64, Arc<Page>)>,
    ahead: Rows<String, Arc<Ahead>>,
    /// Counts the changes to the record.
    pub revision: u64,
}

impl Found {
    /// The changes are counted on from `seen`, which another program may have counted: none of these is
    /// taken for one of those.
    pub fn new(record: Record, seen: u64) -> Self {
        Self {
            given: Given::restored(record.given.iter().map(String::as_str)),
            record,
            revision: seen + 1,
            ..Self::default()
        }
    }

    pub fn record(&self) -> Record {
        let given = self.given.newest().into_iter().map(str::to_owned).collect();
        Record {
            given,
            ..self.record.clone()
        }
    }

    fn change(&mut self) -> &mut Record {
        self.revision += 1;
        &mut self.record
    }

    // --- the addresses that were given ------------------------------------------------------

    /// Adds what the keeper of the record learned since: addresses, whether text of the web came, and
    /// screens in the place of pages.
    pub fn told(&mut self, given: &[String], web: bool, challenges: &[String]) {
        if !given.is_empty() {
            let all = self.given.newest().into_iter();
            let all = all.filter(|digest| !given.iter().any(|new| new == digest));
            self.given = Given::restored(all.chain(given.iter().map(String::as_str)));
        }
        if !given.is_empty() || web && !self.record.web || !challenges.is_empty() {
            let record = self.change();
            record.web |= web;
            for address in challenges {
                note(&mut record.challenges, address);
            }
        }
    }

    /// Remembers the addresses in what a search or a page said.
    pub fn take<'a>(&mut self, texts: impl IntoIterator<Item = &'a str>) {
        self.change().web = true;
        for text in texts {
            self.given.read(text);
        }
    }

    /// Remembers the addresses in the user's own words.
    pub fn hear(&mut self, words: &str) {
        self.given.read(words);
        self.revision += 1;
    }

    fn was_given(&self, address: &str) -> bool {
        self.given.has(address) || self.record.listed.holds(address)
    }

    /// The address to open for `address`: a given one in its one spelling. Else why it is not opened.
    pub fn checked(&self, address: &str) -> Result<String, String> {
        if self.was_given(address) {
            return Ok(spelled(address));
        }
        refusal(address, &self.given).map_or_else(|| Ok(address.to_owned()), Err)
    }

    // --- what was named and listed ----------------------------------------------------------

    /// The address as it was named before, else as it is now, and remembers it.
    pub fn named(&mut self, address: String) -> String {
        let urls = &self.record.urls;
        if has(urls, &address) {
            return address;
        }
        let wanted = canonical(&address, false);
        let known = urls.iter().rev();
        let known = known.clone().find(|it| canonical(it, false) == wanted);
        if let Some(known) = known {
            return known.clone();
        }
        // A clean one is never given back as an unclean one.
        if is_one_word(&address) {
            renew(&mut self.change().urls, &address);
        }
        address
    }

    pub fn renew_url(&mut self, address: &str) {
        renew(&mut self.change().urls, address);
    }

    pub fn renew_post(&mut self, id: &str) {
        renew(&mut self.change().posts, id);
    }

    pub fn head(&mut self, id: &str, head: &str) {
        put(
            &mut self.change().post_heads,
            id.to_owned(),
            head.to_owned(),
        );
    }

    pub fn head_of(&self, id: &str) -> Option<&str> {
        of(&self.record.post_heads, id).map(String::as_str)
    }

    pub fn listed(&self) -> &Numbered {
        &self.record.listed
    }

    pub fn listed_posts(&self) -> &Numbered {
        &self.record.listed_posts
    }

    pub fn list_posts<'a>(&mut self, ids: impl IntoIterator<Item = &'a str>) -> u64 {
        self.change().listed_posts.add(ids)
    }

    /// Lists what a search found, each with its title, address and snippet. The number of the first.
    pub fn list(&mut self, hits: &[crate::search::Hit], query: &str) -> u64 {
        let record = self.change();
        let first = record.listed.add(hits.iter().map(|hit| &*hit.url));
        for (number, hit) in (first..).zip(hits) {
            record.listings.push_back(Listing {
                search: first,
                number,
                url: hit.url.clone(),
                title: hit.title.clone(),
                snippet: hit.snippet.clone(),
                query: query.to_owned(),
            });
        }
        trim(&mut record.listings);
        first
    }

    /// What the search that listed result `number` said of `address`, else the newest that did.
    pub fn listing_of(&self, address: &str, number: Option<u64>) -> Option<&Listing> {
        let of_it = || {
            let all = self.record.listings.iter().rev();
            all.filter(|item| item.url == address)
        };
        let named = of_it().find(|item| Some(item.number) == number);
        named.or_else(|| of_it().next())
    }

    /// The first results of a search that were not read and did not fail, but for `address`.
    pub fn unread_of(&self, search: u64, address: &str) -> Vec<Listing> {
        let mut unread: Vec<_> = self
            .record
            .listings
            .iter()
            .filter(|item| {
                item.search == search
                    && item.url != address
                    && !self.read.iter().any(|(url, ..)| *url == item.url)
                    && !self.has_failed(&item.url)
                    && self.record.listed.get(item.number) == Some(&*item.url)
            })
            .cloned()
            .collect();
        unread.sort_by_key(|item| item.number);
        unread.truncate(FACTS.answers.offered);
        unread
    }

    // --- pages that were read, or not -------------------------------------------------------

    /// The page at `address`, when it was read lately.
    pub fn kept(&mut self, address: &str, now: f64) -> Option<Arc<Page>> {
        let at = self.read.iter().position(|(url, ..)| url == address)?;
        if now - self.read[at].1 > FACTS.answers.page_kept_s {
            return None;
        }
        let row = self.read.remove(at)?;
        let page = row.2.clone();
        self.read.push_back(row);
        Some(page)
    }

    pub fn keep(&mut self, address: &str, page: Arc<Page>, now: f64) {
        match self.read.iter_mut().find(|(url, ..)| url == address) {
            // It keeps its place among those that go first.
            Some(row) => *row = (address.to_owned(), now, page),
            None => self.read.push_back((address.to_owned(), now, page)),
        }
        let over = self.read.len().saturating_sub(FACTS.answers.pages_kept);
        self.read.drain(..over);
    }

    pub fn ahead(&self, address: &str) -> Option<Arc<Ahead>> {
        of(&self.ahead, address).cloned()
    }

    /// Notes that a page is read ahead from now on, unless it was read, is being read or failed.
    pub fn begin(&mut self, address: &str, now: f64) -> Option<Arc<Ahead>> {
        if self.kept(address, now).is_some()
            || self.ahead(address).is_some()
            || self.has_failed(address)
            || self.is_challenged(address)
        {
            return None;
        }
        let ahead = Arc::new(Ahead {
            done: watch::Sender::new(false),
            error: std::sync::OnceLock::new(),
        });
        put(&mut self.ahead, address.to_owned(), ahead.clone());
        Some(ahead)
    }

    pub fn is_blocked(&self, address: &str) -> bool {
        has(&self.record.blocked, &site_of(address))
    }

    pub fn has_failed(&self, address: &str) -> bool {
        has(&self.record.unreadable, address) || self.is_blocked(address)
    }

    pub fn is_challenged(&self, address: &str) -> bool {
        has(&self.record.challenges, &canonical(address, false))
    }

    /// Remembers a site that refused, and a page that did or had no text. The site is the one that
    /// answered, which after a redirect is not the one that was asked.
    pub fn failed(&mut self, address: &str, why: &Unread) {
        if !why.is_refused() && !why.has_no_text() {
            return;
        }
        let site = Some(site_of(&why.address)).filter(|site| !site.is_empty());
        let site = site.unwrap_or_else(|| site_of(address));
        let record = self.change();
        if why.is_challenge() {
            for address in [address, &*why.address] {
                if !address.is_empty() {
                    note(&mut record.challenges, &canonical(address, false));
                }
            }
        }
        note(&mut record.unreadable, address);
        if why.is_refused() && !site.is_empty() {
            note(&mut record.blocked, &site);
        }
    }

    /// Whether the browser may be asked for this page: once, and not on a site that refused it.
    pub fn may_browse(&mut self, address: &str) -> bool {
        let record = &self.record;
        if has(&record.browsed, address) || has(&record.browser_blocked, &site_of(address)) {
            return false;
        }
        note(&mut self.change().browsed, address);
        true
    }

    pub fn was_browsed(&self, address: &str) -> bool {
        has(&self.record.browsed, address)
    }

    pub fn browser_refused(&mut self, address: &str) {
        let site = site_of(address);
        if !site.is_empty() {
            note(&mut self.change().browser_blocked, &site);
        }
    }

    // --- pictures ---------------------------------------------------------------------------

    /// The name a picture is shown by. `searched`: a search listed it, so its address was allowed
    /// with the search.
    pub fn picture(&mut self, image: Image, searched: bool) -> String {
        let record = self.change();
        record.image_number += 1;
        let name = format!("i{}", record.image_number);
        record.images.push_back((name.clone(), image));
        if searched {
            record.searched.push_back(name.clone());
        }
        trim(&mut record.images);
        let images = &record.images;
        record.searched.retain(|name| of(images, name).is_some());
        name
    }

    pub fn image(&self, name: &str) -> Option<&Image> {
        of(&self.record.images, name)
    }

    pub fn is_searched(&self, name: &str) -> bool {
        has(&self.record.searched, name)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_number_is_never_given_twice() {
        let mut listed = Numbered::default();
        assert_eq!(listed.add(["a", "b"]), 1);
        let many: Vec<String> = (0..70).map(|at| format!("c{at}")).collect();
        assert_eq!(listed.add(many.iter().map(String::as_str)), 3);
        assert_eq!(listed.get(1), None);
        assert_eq!(listed.span(), Some((13, 72)));
        assert_eq!(listed.add([]), 73);
    }

    #[test]
    fn a_record_holds_all_but_the_pages() {
        let mut found = Found::default();
        found.take(["See https://a.example/x"]);
        found.head("abc", "r/x: y");
        let name = found.picture(Image::at("t", "https://a.example/p.png", ""), true);
        let text = serde_json::to_string(&found.record()).unwrap();
        let again = Found::new(serde_json::from_str(&text).unwrap(), 0);
        assert_eq!(serde_json::to_string(&again.record()).unwrap(), text);
        assert!(again.was_given("https://a.example/x") && again.is_searched(&name));
        assert_eq!(again.head_of("abc"), Some("r/x: y"));
    }
}
