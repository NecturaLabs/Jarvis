//! `web_search` and `web_read`.

use std::sync::Arc;

use jarvis_contracts::Json;
use jarvis_program::{pyjson::quoted, request};
use serde::Deserialize;
use tokio::time::Instant;

use super::{Cause, Failure, Named, Said, Work, brief, lock, no_retry};
use crate::{
    address::{host, reddit_thread},
    facts::{FACTS, plain, say, seconds},
    found::{Ahead, Image, Listing},
    passages::best,
    reading::{Kind, Page, Unread},
    search::{self, Hit},
    text::{cut_inert, start, strip},
};

/// The most results a search reads with it.
const MOST_READ: i32 = Json::new(include_str!("../../../../contracts/operations/web.json"))
    .at("operations")
    .at("web_search")
    .at("parameters")
    .at("properties")
    .at("read")
    .at("maximum")
    .code();

#[derive(Deserialize)]
pub(super) struct Searches {
    query: String,
    count: Option<usize>,
    read: Option<i64>,
}

#[derive(Deserialize)]
pub(super) struct Reads {
    #[serde(flatten)]
    named: Named,
    #[serde(default)]
    find: String,
}

/// Marks a page as read however its read ends, so that nobody waits for one that was given up.
struct Ends(Arc<Ahead>);

impl Drop for Ends {
    fn drop(&mut self) {
        self.0.done.send_replace(true);
    }
}

/// "<title> (<host>)" with a blank between, or the host alone.
fn headed(title: &str, address: &str) -> String {
    let blank = if title.is_empty() { "" } else { " " };
    format!("{title}{blank}({})", host(address))
}

impl Work {
    /// Searches and lists the results, which may then be read by their numbers. The service's own
    /// answers come first.
    pub(super) async fn web_search(&self, asked: Searches) -> Result<Said, Failure> {
        let Searches { query, count, read } = asked;
        let set = &self.set;
        let reading = read
            .unwrap_or(set.read_first)
            .clamp(0, i64::from(MOST_READ));
        let reading = usize::try_from(reading).unwrap_or(0);
        self.may_send(&query).await?;
        let count = count.unwrap_or(set.results);
        let found = search::pages(&self.client, &set.service, &query, "", count).await;
        let search::Pages { hits, answers, .. } = self.searched(found, |found| &found.engines)?;
        let told = hits
            .iter()
            .flat_map(|hit| [&hit.url, &hit.title, &hit.snippet]);
        self.found().take(told.chain(&answers).map(String::as_str));
        let mut listing = format!("Results for {}:", quoted(&query));
        for answer in &answers {
            listing.push_str("\nDirect answer: ");
            listing.push_str(answer);
        }
        if hits.is_empty() {
            if answers.is_empty() {
                return Ok(Said::own("none"));
            }
            let note = self.with_times("", &listing);
            return Ok(Said::of_the_web(listing, note));
        }
        let first = {
            let mut found = self.found();
            let first = found.list(&hits, &query);
            for hit in &hits {
                found.renew_url(&hit.url);
            }
            first
        };
        for (number, hit) in (first..).zip(&hits) {
            listing.push_str(&format!(
                "\n{number}. {}\n   {}\n   {}",
                headed(&hit.title, &hit.url),
                hit.url,
                hit.snippet
            ));
        }
        self.read_ahead(hits.iter().take(set.read_ahead).map(|hit| &*hit.url));
        if reading == 0 {
            let note = self.with_times("", &listing);
            return Ok(Said::of_the_web(listing, note));
        }
        let listed = listing.chars().count();
        let (read, is_cut) = self.first(&hits, first, &query, reading, listed).await;
        self.found().take([&*read]);
        let text = format!("{listing}\n{read}");
        let note = if is_cut {
            plain("answers", "passages")
        } else {
            ""
        };
        let note = self.with_times(note, &text);
        Ok(Said::of_the_web(text, note))
    }

    /// Begins to read results that a search listed, so that a read of one of them finds it. Not a
    /// Reddit thread, which comes from the archive.
    fn read_ahead<'a>(&self, addresses: impl Iterator<Item = &'a str>) {
        for address in addresses.filter(|address| reddit_thread(address).is_none()) {
            let Some(ahead) = self.found().begin(address, self.uptime()) else {
                continue;
            };
            // Without what holds the reads: a call that is given up then gives them up, too.
            let work = Self {
                aside: Arc::default(),
                ..self.clone()
            };
            let address = address.to_owned();
            let ends = Ends(ahead);
            let read = async move {
                if let Err(why) = work.read_anew(&address).await
                    && (why.is_refused() || why.has_no_text())
                {
                    // What a read would not try again. Any other failure, it does.
                    let _ = ends.0.error.set(why);
                }
                drop(ends);
            };
            lock(&self.aside).reads.spawn(request::carrying(read));
        }
    }

    /// What the first `count` results say, and whether one was cut to its best parts. They are read
    /// side by side and waited for a moment. One that is not read then is said to be so, and a later
    /// read of it waits for it.
    async fn first(
        &self,
        hits: &[Hit],
        first: u64,
        query: &str,
        count: usize,
        listed: usize,
    ) -> (String, bool) {
        let chosen: Vec<_> = (first..)
            .zip(hits)
            .filter(|(_, hit)| reddit_thread(&hit.url).is_none())
            .take(count)
            .collect();
        self.read_ahead(chosen.iter().map(|(_, hit)| &*hit.url));
        let room = self.set.page_chars.saturating_sub(listed) / chosen.len().max(1);
        let room = room.max(FACTS.answers.least_room);
        let until = Instant::now() + seconds(FACTS.answers.read_wait_s);
        let mut parts = Vec::new();
        let mut is_cut = false;
        for (number, hit) in chosen {
            let number = number.to_string();
            let number = ("number", &*number);
            let has_failed = self.found().has_failed(&hit.url);
            if has_failed {
                parts.push(say("answers", "failed_earlier", &[number]));
                continue;
            }
            let wait = until.saturating_duration_since(Instant::now());
            parts.push(match self.read_already(&hit.url, wait).await {
                Err(why) => say("answers", "failed", &[number, ("why", &why.words)]),
                Ok(None) => say("answers", "not_yet", &[number]),
                Ok(Some(page)) => {
                    let parts = best(&page.text, query, room);
                    is_cut |= parts.is_some();
                    let text = parts.as_deref().unwrap_or(&page.text);
                    let head = headed(&page.title, &page.address);
                    format!("Result {}, {head}:\n{}", number.1, cut_inert(text, room))
                }
            });
        }
        (parts.join("\n\n"), is_cut)
    }

    /// Reads a page: the paragraphs that best match `find`, else the search that listed it, when it is
    /// long. A Reddit thread comes from the archive.
    pub(super) async fn web_read(&self, asked: Reads) -> Result<Said, Failure> {
        let address = self.of.named(&asked.named, true)?;
        let address = self.of.admit(&address, &self.set)?;
        if let Some((post, _)) = reddit_thread(&address) {
            // Reddit refuses to serve pages to Jarvis.
            self.found().renew_post(&post);
            return self.thread(&post).await;
        }
        let page = match self.page(&address).await {
            Ok(page) => page,
            Err(why) if why.kind == Kind::NotSent => return Err(Failure::not_sent(why.words)),
            Err(why) => return Err(self.unreadable(&address, &why, asked.named.result)),
        };
        let room = self.set.page_chars;
        let mut found = self.found();
        let mut head = format!("Page {}", headed(&page.title, &page.address));
        if found.was_browsed(&address) {
            head.push_str(", read in the browser");
        }
        head.push(':');
        // Before the text, so that cutting a long page never takes them.
        let pictures = page_pictures(&page, |address| found.is_blocked(address));
        let mut listed = Vec::new();
        for picture in pictures.into_iter().take(FACTS.answers.listed_pictures) {
            let blank = if picture.title.is_empty() { "" } else { " " };
            let title = picture.title.clone();
            let name = found.picture(picture, false);
            listed.push(format!("[image_id {name}]{blank}{title}"));
        }
        if !listed.is_empty() {
            head.push_str("\nPictures: ");
            head.push_str(&listed.join("; "));
        }
        let find = strip(&asked.find);
        let looked_for = if find.is_empty() {
            let own = found.listing_of(&address, asked.named.result);
            own.map(|own| own.query.clone()).unwrap_or_default()
        } else {
            find.to_owned()
        };
        drop(found);
        let parts = best(&page.text, &looked_for, room);
        let note = match &parts {
            None => "",
            Some(_) if find.is_empty() => plain("answers", "passages"),
            Some(_) => plain("answers", "found"),
        };
        let text = parts.as_deref().unwrap_or(&page.text);
        let shown = cut_inert(text, room);
        self.found().take([&*page.title, start(text, room)]);
        let note = self.with_times(note, shown);
        Ok(Said::of_the_web(format!("{head}\n{shown}"), note))
    }

    /// What is said of a page that could not be read. One that would not be tried again gives what the
    /// search said of it and of a few others that were not read: a snippet answers a question more often
    /// than another try.
    fn unreadable(&self, address: &str, why: &Unread, number: Option<u64>) -> Failure {
        let mut text = say("answers", "unread", &[("why", &why.words)]);
        if self.set.offers_browser && !self.set.browses && why.kind == Kind::NoText {
            text.push_str(plain("answers", "by_scripts"));
        }
        let failure = |text| Failure {
            cause: Cause::from(why),
            ..Failure::own(text)
        };
        if !why.is_refused() && !why.has_no_text() {
            return failure(text);
        }
        let limits = &FACTS.answers;
        let (own, others): (Option<Listing>, Vec<Listing>) = {
            let found = self.found();
            let own = found.listing_of(address, number).cloned();
            let others = own.as_ref().map(|own| found.unread_of(own.search, address));
            (own, others.unwrap_or_default())
        };
        let snippet = |of: &Listing| {
            let has_one = !strip(&of.snippet).is_empty();
            has_one.then(|| brief(&of.snippet, limits.snippet))
        };
        let mut lines = Vec::new();
        if let Some(snippet) = own.as_ref().and_then(snippet) {
            lines.push(say("answers", "snippet", &[("snippet", &snippet)]));
        }
        if !others.is_empty() {
            lines.push(plain("answers", "others").into());
        }
        for other in &others {
            let site = Some(host(&other.url)).filter(|site| !site.is_empty());
            let site = site.unwrap_or_else(|| "that page".into());
            let snippet = snippet(other).map(|snippet| format!(": {snippet}"));
            lines.push(format!(
                "{}. {} ({site}){}",
                other.number,
                brief(&other.title, limits.title),
                snippet.unwrap_or_default()
            ));
        }
        if lines.is_empty() {
            return failure(format!("{text}. {}", no_retry()));
        }
        let more = if others.is_empty() {
            "."
        } else {
            plain("answers", "or_others")
        };
        let more = say("answers", "from_snippets", &[("more", more)]);
        Failure {
            from_web: true,
            note: format!("{} {more}", no_retry()),
            ..failure(format!("{text}.\n{}", lines.join("\n")))
        }
    }
}

/// The pictures a page shows, its own first, but none from a site that refused.
pub(super) fn page_pictures(page: &Page, is_refused: impl Fn(&str) -> bool) -> Vec<Image> {
    let mut own_words = page.title.clone();
    if own_words.is_empty() {
        own_words = host(&page.address);
    }
    let own = Some((&page.image, &own_words)).filter(|(image, _)| !image.is_empty());
    let shown = page.images.iter().map(|(image, words)| (image, words));
    let mut found: Vec<Image> = Vec::new();
    for (image, words) in own.into_iter().chain(shown) {
        if !found.iter().any(|one| one.image_url == *image) && !is_refused(image) {
            found.push(Image::at(words, image, &page.address));
        }
    }
    found
}
