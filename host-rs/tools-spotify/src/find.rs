//! Finds what a request names: in the owner's own library, their playlists and Spotify's search.

use std::sync::Arc;

use jarvis_tools_web::text::is_space;

use crate::{
    api::is_true,
    facts::{FACTS, say},
    failed::Done,
    heard::names_of,
    names::{self, Item, objs, similarity, text},
    ops::Call,
};

/// The best candidate for a request, with how well it matched.
#[derive(Clone)]
pub struct Hit {
    pub kind: String,
    pub item: Item,
    pub score: f64,
}

/// How a hit ranks: the artist named, the exact title, then the likeness.
type Rank = (bool, bool, f64);

/// What is looked for.
#[derive(Clone, Copy)]
pub struct Wanted<'a> {
    pub query: &'a str,
    pub artist: &'a str,
}

fn is_song(kind: &str) -> bool {
    matches!(kind, "track" | "album")
}

/// The first of the best, as Python's `max` picks it.
fn first_best<T>(ranked: impl Iterator<Item = (Rank, T)>) -> Option<(Rank, T)> {
    ranked.fold(None, |best, next| match best {
        Some(best) if next.0.partial_cmp(&best.0) != Some(std::cmp::Ordering::Greater) => {
            Some(best)
        }
        _ => Some(next),
    })
}

/// The candidate whose name is spelt most like what was heard, if it is alike enough.
pub fn best_match<'a>(heard: &str, candidates: &'a [Item], threshold: f64) -> Option<&'a Item> {
    let named = candidates.iter().filter(|item| is_true(item.get("uri")));
    let ranked = named.map(|item| ((true, true, similarity(heard, text(item, "name"))), item));
    first_best(ranked)
        .filter(|((_, _, score), _)| *score >= threshold)
        .map(|(_, item)| item)
}

impl Call<'_> {
    async fn learn(&self, items: impl Iterator<Item = &Item>, wanted: Wanted<'_>) {
        let mut names = vec![wanted.query.to_owned(), wanted.artist.to_owned()];
        names.extend(items.flat_map(names_of));
        self.kept.heard.learn(self.caller, names).await;
    }

    fn rank(&self, item: &Item, kind: &str, wanted: Wanted<'_>) -> Rank {
        let like = |heard: &str, name: &str| self.kept.heard.likeness(heard, name);
        let (name, loose) = (text(item, "name"), self.setting.loose_match);
        let said = names::letters(wanted.query);
        let (mut score, mut exact) = (like(wanted.query, name), said == names::letters(name));
        if is_song(kind) {
            let title = names::base_title(name);
            score = score.max(like(wanted.query, &title));
            exact |= said == names::letters(&title);
        }
        let by_artist = wanted.artist.is_empty()
            || match kind {
                "artist" => like(wanted.artist, name) >= loose,
                "track" | "album" => objs(item.get("artists"))
                    .iter()
                    .any(|artist| like(wanted.artist, text(artist, "name")) >= loose),
                _ => true,
            };
        (by_artist, exact, score)
    }

    pub async fn best_hit(&self, hits: &[Item], kind: &str, wanted: Wanted<'_>) -> Option<Hit> {
        self.learn(hits.iter(), wanted).await;
        let named = hits.iter().filter(|item| is_true(item.get("uri")));
        let ranked = named.map(|item| (self.rank(item, kind, wanted), item));
        first_best(ranked).map(|((_, _, score), item)| Hit {
            kind: kind.into(),
            item: item.clone(),
            score,
        })
    }

    /// The owner's own item most like `query`, of any kind: the kind asked for may be a guess.
    pub async fn library_match(&self, query: &str) -> Done<Option<Hit>> {
        let kept = 2.0 * self.setting.library_refresh_s;
        let library = self.api.library(kept).await?;
        let items = || library.items().filter(|(_, item)| is_true(item.get("uri")));
        let wanted = Wanted { query, artist: "" };
        self.learn(items().map(|(_, item)| item), wanted).await;
        let ranked = items().map(|(kind, item)| {
            let score = self.kept.heard.likeness(query, text(item, "name"));
            ((true, true, score), (kind, item))
        });
        let best = first_best(ranked).filter(|(rank, _)| rank.2 >= self.setting.loose_match);
        Ok(best.map(|((_, _, score), (kind, item))| Hit {
            kind: kind.into(),
            item: item.clone(),
            score,
        }))
    }

    /// The first page of a search. With an artist it looks for title and artist as such, and then
    /// for the plain words.
    pub async fn search_hits(&self, kind: &str, wanted: Wanted<'_>) -> Done<Vec<Item>> {
        let Wanted { query, artist } = wanted;
        if artist.is_empty() || !is_song(kind) {
            return Ok(self.api.search(query, kind, 0).await?.0);
        }
        let (title, by) = (names::unquoted(query), names::unquoted(artist));
        let filtered = format!("{kind}:\"{title}\" artist:\"{by}\"");
        let found = self.api.search(&filtered, kind, 0).await?.0;
        if !found.is_empty() {
            return Ok(found);
        }
        let plain = format!("{query} {artist}");
        Ok(self.api.search(&plain, kind, 0).await?.0)
    }

    /// Whether the owner's item is close and beats the search's best hit outright.
    async fn beats(&self, mine: &Hit, best: Option<&Hit>, kind: &str, wanted: Wanted<'_>) -> bool {
        self.learn([&mine.item].into_iter(), wanted).await;
        let outright = best.is_none_or(|best| mine.kind == kind && mine.score > best.score);
        let by_artist = self.rank(&mine.item, &mine.kind, wanted).0;
        mine.score >= self.setting.close_match && outright && by_artist
    }

    /// Whether a hit is what was asked: by the artist named, and its name like the request. A
    /// request may say the title with its artists, and a playlist's name may hold all of it.
    pub async fn alike(&self, hit: &Hit, wanted: Wanted<'_>) -> bool {
        self.learn([&hit.item].into_iter(), wanted).await;
        let (by_artist, exact, score) = self.rank(&hit.item, &hit.kind, wanted);
        let loose = self.setting.loose_match;
        if !by_artist {
            return false;
        }
        if exact || score >= loose {
            return true;
        }
        let name = text(&hit.item, "name");
        let title = if is_song(&hit.kind) {
            names::base_title(name)
        } else {
            name.to_owned()
        };
        let said = names::letters(wanted.query);
        if hit.kind == "playlist"
            && said.chars().count() >= FACTS.limits.contained
            && names::letters(&title).contains(&said)
        {
            return true;
        }
        let artists = objs(hit.item.get("artists"));
        let who: Vec<&str> = artists.iter().map(|artist| text(artist, "name")).collect();
        let who = who.join(" ");
        if who.is_empty() {
            return false;
        }
        let both = [format!("{title} {who}"), format!("{who} {title}")];
        self.kept.heard.learn(self.caller, both.to_vec()).await;
        let like = |name: &String| self.kept.heard.likeness(wanted.query, name) >= loose;
        both.iter().any(like)
    }

    /// Whether a hit is as good as a search gets: close by name, and by the artist named.
    pub async fn close(&self, hit: Option<&Hit>, wanted: Wanted<'_>) -> bool {
        let Some(hit) = hit else { return false };
        self.learn([&hit.item].into_iter(), wanted).await;
        hit.score >= self.setting.close_match && self.rank(&hit.item, &hit.kind, wanted).0
    }

    /// Searches wider for what the first page did not hold, and gives the best of everything. It
    /// stops at the first close hit, after three searches or when its time is up.
    pub async fn widened(
        &self,
        hits: Vec<Item>,
        kind: &str,
        wanted: Wanted<'_>,
    ) -> Done<Option<Hit>> {
        let (limits, query) = (&FACTS.limits, wanted.query);
        let deadline = self.now().await + limits.widen_s;
        let (page, searches) = (limits.search_page, limits.wider_searches);
        let mut plan: Vec<(String, u64)> = if !wanted.artist.is_empty() && is_song(kind) {
            let both = format!("{query} {}", wanted.artist);
            vec![(both, 0), (query.into(), 0), (query.into(), page)]
        } else {
            (1..=searches).map(|n| (query.into(), page * n)).collect()
        };
        plan.truncate(usize::try_from(searches).unwrap_or(usize::MAX));
        let mut found = hits;
        let mut best = self.best_hit(&found, kind, wanted).await;
        let mut ended: Vec<String> = Vec::new();
        for (search, offset) in plan {
            if ended.contains(&search) || self.now().await >= deadline {
                continue;
            }
            let more = self.api.search(&search, kind, offset).await?.0;
            if more.is_empty() {
                ended.push(search);
                continue;
            }
            found.extend(more);
            best = self.best_hit(&found, kind, wanted).await;
            if self.close(best.as_ref(), wanted).await {
                break;
            }
        }
        Ok(best)
    }

    /// What to play, and the closest hit seen, to name when nothing is played. A hit unlike the
    /// request, or by another artist than the one named, is never played.
    pub async fn find(&self, kind: &str, wanted: Wanted<'_>) -> Done<(Option<Hit>, Option<Hit>)> {
        let hits = self.search_hits(kind, wanted).await?;
        let mut best = self.best_hit(&hits, kind, wanted).await;
        let perfect = best.as_ref().is_some_and(|best| best.score >= 1.0);
        if perfect && self.close(best.as_ref(), wanted).await {
            return Ok((best.clone(), best));
        }
        let mine = self.library_match(wanted.query).await?;
        if let Some(mine) = &mine
            && self.beats(mine, best.as_ref(), kind, wanted).await
        {
            return Ok((Some(mine.clone()), Some(mine.clone())));
        }
        if !self.close(best.as_ref(), wanted).await {
            best = self.widened(hits, kind, wanted).await?;
            if let Some(mine) = &mine
                && self.beats(mine, best.as_ref(), kind, wanted).await
            {
                return Ok((Some(mine.clone()), Some(mine.clone())));
            }
        }
        if self.close(best.as_ref(), wanted).await {
            return Ok((best.clone(), best));
        }
        let good = match &best {
            Some(best) => self.alike(best, wanted).await,
            None => false,
        };
        if let Some(mine) = mine {
            self.learn([&mine.item].into_iter(), wanted).await;
            let beats = best.as_ref().is_none_or(|best| mine.score > best.score);
            if self.rank(&mine.item, &mine.kind, wanted).0 && (!good || beats) {
                return Ok((Some(mine.clone()), Some(mine)));
            }
        }
        Ok((best.clone().filter(|_| good), best))
    }

    /// A playlist to play: the owner's own first, and a public one unless they said it is theirs.
    pub async fn find_playlist(&self, query: &str, mine: bool, genre: bool) -> Done<Option<Hit>> {
        let (close, loose) = (self.setting.close_match, self.setting.loose_match);
        let wanted = Wanted { query, artist: "" };
        let was_kept = self.playlists_kept().await;
        let owned = self.playlists(false).await?;
        let mut own = self.best_hit(&owned, "playlist", wanted).await;
        if was_kept && own.as_ref().is_none_or(|own| own.score < close) {
            let owned = self.playlists(true).await?;
            let fresh = self.best_hit(&owned, "playlist", wanted).await;
            if let Some(fresh) = fresh
                && own.as_ref().is_none_or(|own| fresh.score > own.score)
            {
                own = Some(fresh);
            }
        }
        if own.as_ref().is_some_and(|own| own.score >= close) {
            return Ok(own);
        }
        let own = own.filter(|own| own.score >= loose);
        if mine {
            return Ok(own);
        }
        let hits = self.api.search(query, "playlist", 0).await?.0;
        let mut public = self.best_hit(&hits, "playlist", wanted).await;
        let is_close = |hit: &Option<Hit>| hit.as_ref().is_some_and(|hit| hit.score >= close);
        if is_close(&public) {
            return Ok(public);
        }
        if !genre {
            public = self.widened(hits, "playlist", wanted).await?;
            if is_close(&public) {
                return Ok(public);
            }
        }
        if let Some(own) = own
            && public
                .as_ref()
                .is_none_or(|public| own.score > public.score)
        {
            return Ok(Some(own));
        }
        Ok(match public {
            // A genre is no name: Spotify's own order of hits decides.
            Some(public) if genre || self.alike(&public, wanted).await => Some(public),
            _ => None,
        })
    }

    async fn playlists_kept(&self) -> bool {
        let at = self.kept.playlists.lock().await.as_ref().map(|(at, _)| *at);
        match at {
            Some(at) => self.now().await - at < FACTS.limits.playlists_kept_s,
            None => false,
        }
    }

    /// The owner's playlists, kept for a few minutes.
    pub async fn playlists(&self, fresh: bool) -> Done<Arc<Vec<Item>>> {
        let now = self.now().await;
        let mut kept = self.kept.playlists.lock().await;
        if let Some((at, found)) = kept.as_ref()
            && !fresh
            && now - at < FACTS.limits.playlists_kept_s
        {
            return Ok(found.clone());
        }
        let found = Arc::new(self.api.my_playlists().await?);
        *kept = Some((now, found.clone()));
        Ok(found)
    }

    /// The one item whose name is most like `heard` ("the kitchen speaker"). When the best are
    /// about as alike as each other, the names to choose from.
    pub async fn named<T>(
        &self,
        heard: &str,
        items: &[T],
        name: impl Fn(&T) -> String,
    ) -> Result<Option<usize>, Vec<String>> {
        let limits = &FACTS.limits;
        let said = without_article(heard);
        let mut all = vec![said.to_owned()];
        all.extend(items.iter().map(&name));
        self.kept.heard.learn(self.caller, all).await;
        let scores: Vec<f64> = items
            .iter()
            .map(|item| self.kept.heard.likeness(said, &name(item)))
            .collect();
        let best = scores.iter().copied().fold(0.0, f64::max);
        if items.is_empty() || best < limits.name_likeness {
            return Ok(None);
        }
        if best >= limits.name_exact {
            return Ok(scores.iter().position(|score| *score >= limits.name_exact));
        }
        let near = |at: &usize| scores[*at] >= best - limits.name_tie;
        let close: Vec<usize> = (0..items.len()).filter(near).collect();
        let folded = |at: &usize| names::folded(&name(&items[*at]));
        if close.iter().all(|at| folded(at) == folded(&close[0])) {
            return Ok(Some(close[0]));
        }
        let mut close = close;
        close.sort_by_cached_key(folded);
        Err(close.iter().map(|at| name(&items[*at])).collect())
    }
}

/// "the kitchen speaker" without its first word, when that is "the", "my" or "our".
fn without_article(heard: &str) -> &str {
    let said = heard.trim_matches(is_space);
    let Some((first, rest)) = said.split_once(is_space) else {
        return said;
    };
    if matches!(names::folded(first).as_str(), "the" | "my" | "our") {
        rest.trim_start_matches(is_space)
    } else {
        said
    }
}

/// What nothing on Spotify matched, as the reason of a failure.
pub fn no_match(query: &str, artist: &str, kind: &str) -> String {
    let by = if artist.is_empty() {
        String::new()
    } else {
        format!(" by {artist}")
    };
    let a = if kind.starts_with(['a', 'e', 'i', 'o', 'u']) {
        "an"
    } else {
        "a"
    };
    let fill = [("query", query), ("by", &by), ("a", a), ("kind", kind)];
    say("play", "no_match", &fill)
}
