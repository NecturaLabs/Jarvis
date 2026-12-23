//! `image_search`, `see_pictures` and `show_image`.

use std::sync::Arc;

use jarvis_contracts::Json;
use jarvis_outgoing::url::split;
use jarvis_program::{pyjson::quoted, request};
use serde::Deserialize;
use tokio::{sync::Semaphore, task::JoinSet};

use super::{Failure, Named, NotShown, Said, Seen, Work};
use crate::{
    address::{Target, host, is_one_word},
    facts::{FACTS, plain, say},
    found::Image,
    reading::Kind,
    search,
    text::strip,
};

/// How the names of pictures' files end.
const ENDINGS: [&str; 6] = Json::new(include_str!("../../../../contracts/files.json"))
    .at("pictures")
    .list();

#[derive(Deserialize)]
pub(super) struct Searches {
    query: String,
    count: Option<usize>,
}

#[derive(Default, Deserialize)]
#[serde(default)]
pub(super) struct Sees {
    image_ids: Option<Vec<String>>,
    url: Option<String>,
    result: Option<u64>,
}

#[derive(Deserialize)]
pub(super) struct Shows {
    image_id: String,
}

fn name_of(given: &str) -> String {
    strip(given).to_lowercase()
}

/// An address that is only shown beside a picture, or "". With `of_a_page`, a site's own first page is
/// none: it does not link to this picture.
fn shown_address(address: &str, of_a_page: bool) -> &str {
    let is_long = address.chars().count() > FACTS.answers.address;
    if address.contains('\\') || is_long || !is_one_word(address) || Target::read(address).is_err()
    {
        return "";
    }
    let is_first = split(address).is_none_or(|parts| {
        let asks = |part: &Option<String>| part.as_deref().is_some_and(|part| !part.is_empty());
        matches!(&*parts.path, "" | "/") && !asks(&parts.query) && !asks(&parts.fragment)
    });
    if of_a_page && is_first { "" } else { address }
}

fn is_picture(address: &str) -> bool {
    let path = split(address).map(|parts| parts.path).unwrap_or_default();
    let name = path
        .trim_end_matches('/')
        .rsplit('/')
        .next()
        .unwrap_or_default();
    let ending = name.trim_start_matches('.').rsplit_once('.');
    ending.is_some_and(|(_, ending)| ENDINGS.iter().any(|it| it.eq_ignore_ascii_case(ending)))
}

impl Work {
    /// Searches for pictures and lists them by name, for `show_image` and `see_pictures`.
    pub(super) async fn image_search(&self, asked: Searches) -> Result<Said, Failure> {
        let query = asked.query;
        self.may_send(&query).await?;
        let count = asked.count.unwrap_or(self.set.results);
        let found = search::pictures(&self.client, &self.set.service, &query, count).await;
        let pictures = self.searched(found, |found| &found.engines)?.pictures;
        let mut found = self.found();
        // One on a site that refused would be refused when it is shown.
        let pictures = pictures.into_iter();
        let pictures: Vec<Image> = pictures
            .filter(|one| !found.is_blocked(&one.image_url))
            .collect();
        if pictures.is_empty() {
            return Ok(Said::own("no_pictures"));
        }
        for one in &pictures {
            found.take([&*one.title, &*one.page_url, &*one.image_url]);
        }
        let mut text = format!("Pictures for {}:", quoted(&query));
        for (number, one) in (1..).zip(pictures) {
            let size = if one.width > 0 && one.height > 0 {
                format!(", {}x{}", one.width, one.height)
            } else {
                String::new()
            };
            let source = shown_address(&one.page_url, true);
            let source = if source.is_empty() {
                shown_address(&one.image_url, false)
            } else {
                source
            };
            let source = if source.is_empty() {
                String::new()
            } else {
                format!("\n   Result URL: {source}")
            };
            let (title, host) = (one.title.clone(), host(one.place()));
            let name = found.picture(one, true);
            text.push_str(&format!(
                "\n{number}. {title} ({host}){size} [image_id {name}]{source}"
            ));
        }
        Ok(Said::of_the_web(text, String::new()))
    }

    /// Asks before pictures are fetched whose addresses a page named.
    async fn may_fetch(&self, pictures: &[&Image]) -> Result<(), Failure> {
        let mut addresses: Vec<String> = Vec::new();
        for address in pictures.iter().flat_map(|one| one.addresses()) {
            if !addresses.iter().any(|known| known == address) {
                addresses.push(address.to_owned());
            }
        }
        let why = self.why_not(&addresses).await;
        why.map_or(Ok(()), |why| Err(Failure::not_sent(why)))
    }

    /// The picture at an address, or the pictures of the page there. What is no page is taken as a
    /// picture, and fetching it says whether it is one.
    async fn pictures_at(&self, address: &str) -> Result<Vec<Image>, Failure> {
        let itself = || vec![Image::at("", address, address)];
        if is_picture(address) {
            return Ok(itself());
        }
        let page = match self.page(address).await {
            Ok(page) => page,
            Err(why) if why.kind == Kind::NotSent => return Err(Failure::not_sent(why.words)),
            Err(_) => return Ok(itself()),
        };
        let mut pictures = {
            let found = self.found();
            super::search::page_pictures(&page, |address| found.is_blocked(address))
        };
        if pictures.is_empty() {
            return Err(Failure::own(plain("answers", "no_page_pictures")));
        }
        pictures.truncate(FACTS.answers.seen_pictures);
        self.may_fetch(&pictures.iter().collect::<Vec<_>>()).await?;
        Ok(pictures)
    }

    /// Fetches pictures for the model to see: those with these names, or at one address.
    pub(super) async fn see_pictures(&self, asked: Sees) -> Result<Said, Failure> {
        let names = asked.image_ids.unwrap_or_default();
        let names: Vec<_> = names.iter().map(|name| name_of(name)).collect();
        if names.is_empty() == (asked.url.is_none() && asked.result.is_none()) {
            return Err(Failure::own(plain("answers", "ids_or_address")));
        }
        let most = FACTS.answers.seen_pictures;
        let pictures = if names.is_empty() {
            let named = Named {
                result: asked.result,
                url: asked.url.unwrap_or_default(),
                ..Named::default()
            };
            let address = self.of.named(&named, true)?;
            let address = self.of.admit(&address, &self.set)?;
            self.pictures_at(&address).await?
        } else {
            let (pictures, of_pages) = {
                let found = self.found();
                let all: Option<Vec<Image>> = names
                    .iter()
                    .map(|name| found.image(name).cloned())
                    .collect();
                let unknown = || Failure::own(plain("answers", "unknown_picture"));
                let mut all = all.ok_or_else(unknown)?;
                all.truncate(most);
                let of_pages = names.iter().map(|name| !found.is_searched(name));
                (all, of_pages.collect::<Vec<_>>())
            };
            let asked = pictures.iter().zip(of_pages);
            let asked: Vec<_> = asked.filter_map(|(one, ask)| ask.then_some(one)).collect();
            self.may_fetch(&asked).await?;
            pictures
        };
        let at_full_size = pictures.len() <= FACTS.answers.full_size_pictures;
        let turns = Arc::new(Semaphore::new(FACTS.answers.seen_together));
        let mut looks = JoinSet::new();
        for (at, picture) in pictures.iter().cloned().enumerate() {
            let (work, turns) = (self.clone(), turns.clone());
            looks.spawn(request::carrying(async move {
                let _turn = turns.acquire().await;
                (at, work.see(&picture, at + 1, at_full_size).await)
            }));
        }
        let mut seen: Vec<_> = pictures.iter().map(|_| Err(String::new())).collect();
        while let Some(look) = looks.join_next().await {
            if let Ok((at, look)) = look {
                seen[at] = look;
            }
        }
        if seen.iter().all(Result::is_err) {
            let mut why: Vec<String> = Vec::new();
            for reason in seen.into_iter().filter_map(Result::err) {
                if !why.contains(&reason) {
                    why.push(reason);
                }
            }
            return Err(Failure {
                from_web: true, // a reason may hold a page's address
                ..Failure::own(say("answers", "none_seen", &[("why", &why.join("; "))]))
            });
        }
        let mut text = "Pictures, in the order they follow:".to_owned();
        for (number, (picture, look)) in (1..).zip(pictures.iter().zip(seen)) {
            let blank = if picture.title.is_empty() { "" } else { " " };
            let said = match look {
                Ok((width, height)) => format!("{width} by {height}"),
                Err(why) => format!("not seen: {why}"),
            };
            text.push_str(&format!(
                "\n{number}.{blank}{} ({}), {said}",
                picture.title,
                host(picture.place())
            ));
        }
        Ok(Said::of_the_web(text, String::new()))
    }

    /// Shows the model one picture, by the first of its addresses that gives one. It is named by its
    /// number and site only: its title is a page's words, which go into the answer alone.
    async fn see(
        &self,
        picture: &Image,
        number: usize,
        at_full_size: bool,
    ) -> Result<(u64, u64), String> {
        let mut why = String::new();
        for address in picture.addresses() {
            let source = match self.fetch(address, true).await {
                Ok(source) => source,
                Err(unread) => {
                    why = unread.words;
                    continue;
                }
            };
            let site = Some(host(picture.place())).filter(|site| !site.is_empty());
            let site = site.unwrap_or_else(|| "the web".into());
            let seen = Seen {
                number,
                name: format!("picture {number} from {site}"),
                at_full_size,
                source,
            };
            match self.world.see(seen).await {
                Ok(size) => return Ok(size),
                Err(unfit) => why = unfit,
            }
        }
        Err(why)
    }

    /// Shows the user a picture that a search or a page listed.
    pub(super) async fn show_image(&self, asked: Shows) -> Result<Said, Failure> {
        let name = name_of(&asked.image_id);
        let (picture, is_searched) = {
            let found = self.found();
            (found.image(&name).cloned(), found.is_searched(&name))
        };
        let Some(picture) = picture else {
            return Err(Failure::own(plain("answers", "no_such_picture")));
        };
        if !is_searched {
            self.may_fetch(&[&picture]).await?;
        }
        let mut last = String::new();
        for address in picture.addresses() {
            let shown = match self.fetch(address, true).await {
                Ok(source) => self.world.show(&picture.title, source).await,
                Err(unread) => Err(NotShown::Unfetched(unread.words)),
            };
            last = match shown {
                Ok(shown) => {
                    let (title, host) = (&picture.title, host(picture.place()));
                    let text = format!(
                        "{title} ({host}), {} by {} pixels",
                        shown.width, shown.height
                    );
                    return Ok(Said {
                        picture: shown.path,
                        caption: format!("{title} · {host}"),
                        ..Said::of_the_web(text, plain("answers", "displayed").into())
                    });
                }
                Err(NotShown::Unkept(why)) => {
                    let why = say("answers", "not_kept", &[("why", &why)]);
                    return Err(Failure::own(why));
                }
                Err(NotShown::Unfit(why)) => say("answers", "not_shown", &[("why", &why)]),
                Err(NotShown::Unfetched(why)) => say("answers", "not_fetched", &[("why", &why)]),
            };
        }
        let why = say("answers", "try_another", &[("why", &last)]);
        Err(Failure::own(why))
    }
}
