//! Puts songs in the queue: each song once, whatever its version, and none that is there already.

use std::collections::HashSet;

use http::Method;
use jarvis_tools_web::text::is_space;

use crate::{
    api::{Request, is_true},
    facts::{FACTS, say},
    failed::{Done, Kind},
    find::{Wanted, best_match},
    heard::names_of,
    log,
    names::{self, Item, identities, objs, step, text, with_artists},
    ops::{Answer, Call, Prefix, Sent, asked, count_of, line, plural},
};

/// What is queued or playing now, and what Jarvis queued lately.
struct Taken {
    live: HashSet<String>,
    recent: HashSet<String>,
}

impl Taken {
    fn is_live(&self, item: &Item) -> bool {
        identities(item).iter().any(|id| self.live.contains(id))
    }

    fn holds(&self, item: &Item) -> bool {
        self.is_live(item) || identities(item).iter().any(|id| self.recent.contains(id))
    }
}

/// The songs to queue, and those left out because they are there already.
#[derive(Default)]
struct Picked {
    songs: Vec<Item>,
    skipped: Vec<Item>,
}

impl Picked {
    fn add(&mut self, item: Item, taken: &Taken) {
        if taken.holds(&item) {
            self.skipped.push(item);
        } else {
            self.songs.push(item);
        }
    }
}

const ARTIST: &str = "spotify:artist:";

impl Call<'_> {
    pub async fn queue(&self, args: &Item) -> Done<Answer> {
        let deadline = self.now().await + FACTS.limits.queue_s;
        let count = count_of(args);
        let taken = self.queued_now().await?;
        let picked = self.candidates(args, &taken, count, deadline).await?;
        if picked.songs.is_empty() {
            return Ok(self.none_to_queue(args, &picked, &taken, deadline).await);
        }
        let mut queued: Vec<String> = Vec::new();
        for song in &picked.songs {
            if !queued.is_empty() && self.now().await >= deadline {
                return Ok(part(&queued, count, "out_of_time", "no_retry"));
            }
            // The caller knows of it before it is sent: if this program then ends, the song is not
            // queued a second time.
            self.remember(song).await;
            let request = Request::to("/me/player/queue").with("uri", text(song, "uri"));
            let sent = self.player_call(Method::POST, request).await;
            let uncertain = matches!(&sent, Err(failed) if failed.kind == Kind::Uncertain);
            if sent.is_ok() || uncertain {
                self.remember(song).await;
            } else {
                let mut recent = self.kept.recent();
                for id in identities(song) {
                    recent.remove(&id);
                }
            }
            match sent {
                Ok(()) => queued.push(with_artists(song)),
                Err(failed) if queued.is_empty() => return Err(failed),
                Err(_) if uncertain => return Ok(part(&queued, count, "maybe", "no_retry")),
                Err(_) => return Ok(part(&queued, count, "failed", "go_on")),
            }
        }
        Ok(done(&queued, count, !picked.skipped.is_empty()))
    }

    async fn none_to_queue(
        &self,
        args: &Item,
        picked: &Picked,
        taken: &Taken,
        deadline: f64,
    ) -> Answer {
        if !picked.skipped.is_empty() {
            let live = picked.skipped.iter().any(|song| taken.is_live(song));
            let name = if live { "already" } else { "lately" };
            return Answer::new(say("queue", name, &[])).note(say("queue", "in_queue", &[]));
        }
        let reason = if self.now().await >= deadline {
            say("queue", "no_time", &[])
        } else {
            say("queue", "no_match", &[("query", asked(args, "query"))])
        };
        Answer::failed(line(Prefix::Failed, &reason, &step("tell")))
    }

    /// Reads Spotify's own list, which is partial and can lag, and what Jarvis sent lately. With
    /// the list read, a song sent counts only for its own length and a minute. Without it, the
    /// memory alone guards, for half an hour.
    async fn queued_now(&self) -> Done<Taken> {
        let (now, limits) = (self.now().await, &FACTS.limits);
        self.kept
            .recent()
            .retain(|_, sent| now - sent.at < limits.queued_kept_s);
        let (mut live, mut read) = (HashSet::new(), true);
        match self.api.queue().await {
            Ok((current, queued)) => {
                live.extend(current.iter().chain(&queued).flat_map(identities));
            }
            Err(failed) if failed.is_login() => return Err(failed),
            Err(failed) => read = failed.kind == Kind::NoDevice,
        }
        let mut recent = self.kept.recent();
        if read {
            recent.retain(|_, sent| now - sent.at < sent.length + limits.queue_lag_s);
        } else {
            log::queue_unread();
        }
        let recent = recent.keys().cloned().collect();
        Ok(Taken { live, recent })
    }

    /// Notes that a song was sent to the queue, so that a quick repeat is not sent.
    async fn remember(&self, song: &Item) {
        let length = song.get("duration_ms").and_then(serde_json::Value::as_u64);
        let length = length.filter(|length| *length > 0).map(names::from_ms);
        let sent = Sent {
            at: self.now().await,
            length: length.unwrap_or(FACTS.limits.song_s),
        };
        let songs = identities(song).map(|id| (id, sent));
        self.kept.recent().extend(songs);
        self.keep().await;
    }

    async fn candidates(
        &self,
        args: &Item,
        taken: &Taken,
        count: usize,
        deadline: f64,
    ) -> Done<Picked> {
        let shuffled = is_true(args.get("random_order"));
        let query = asked(args, "query");
        let artist = asked(args, "artist").trim_matches(is_space);
        let mut picked = if count == 1 && !shuffled {
            self.single(Wanted { query, artist }, taken).await?
        } else {
            // Several songs are an artist's.
            let name = if artist.is_empty() { query } else { artist };
            let wanted = if shuffled {
                self.setting.queue_max * 2
            } else {
                count
            };
            self.collect(name, wanted, taken, deadline).await?
        };
        if shuffled {
            let songs = &picked.songs;
            let drawn = self.api.world.sample(songs.len(), count.min(songs.len()));
            let drawn = drawn.await;
            picked.songs = drawn
                .iter()
                .filter_map(|at| songs.get(*at).cloned())
                .collect();
        }
        picked.songs.truncate(count);
        Ok(picked)
    }

    /// The one song a title and artist name. Nothing like the request queues nothing.
    async fn single(&self, wanted: Wanted<'_>, taken: &Taken) -> Done<Picked> {
        let mut hits = self.search_hits("track", wanted).await?;
        hits.retain(|hit| is_true(hit.get("uri")));
        let mut best = self.best_hit(&hits, "track", wanted).await;
        if !self.close(best.as_ref(), wanted).await {
            best = self.widened(hits, "track", wanted).await?;
        }
        let mut picked = Picked::default();
        if let Some(best) = best
            && self.alike(&best, wanted).await
        {
            picked.add(best.item, taken);
        }
        Ok(picked)
    }

    /// The search for an artist's own songs, and the artist's URI. One nobody knows is searched as
    /// plain words, and there is no URI to go by.
    async fn artist_search(&self, name: &str) -> Done<(String, String)> {
        let artists = self.api.search(name, "artist", 0).await?.0;
        let close = self.setting.close_match;
        let first = &artists[..artists.len().min(1)];
        let listed = best_match(name, first, close).or_else(|| best_match(name, &artists, close));
        let named = match listed {
            Some(named) => Some(named.clone()),
            None => {
                let mine = self.library_match(name).await?;
                mine.filter(|mine| mine.kind == "artist")
                    .map(|mine| mine.item)
            }
        };
        Ok(match named {
            None => (name.to_owned(), String::new()),
            Some(named) => (
                format!("artist:\"{}\"", names::unquoted(text(&named, "name"))),
                text(&named, "uri").to_owned(),
            ),
        })
    }

    /// Up to `wanted` different new songs by whom `name` names, page after page.
    async fn collect(
        &self,
        name: &str,
        wanted: usize,
        taken: &Taken,
        deadline: f64,
    ) -> Done<Picked> {
        let (search, uri) = self.artist_search(name).await?;
        let by = if uri.is_empty() { name } else { &uri };
        let (mut picked, mut seen, mut offset) = (Picked::default(), HashSet::new(), 0);
        for _ in 0..self.setting.search_pages {
            if self.now().await >= deadline {
                break;
            }
            let (songs, returned) = self.api.search(&search, "track", offset).await?;
            offset += returned;
            if returned == 0 {
                break;
            }
            if !by.starts_with(ARTIST) {
                let mut all = vec![by.to_owned()];
                all.extend(songs.iter().flat_map(names_of));
                self.kept.heard.learn(self.caller, all).await;
            }
            for song in songs {
                let [_, key] = identities(&song);
                if is_true(song.get("uri")) && !seen.contains(&key) && self.is_by(by, &song) {
                    seen.insert(key);
                    picked.add(song, taken);
                }
            }
            if picked.songs.len() >= wanted {
                break;
            }
        }
        Ok(picked)
    }

    /// Whether a track is what a request for several songs named: by the artist with that URI, or
    /// with an artist or title like the name.
    fn is_by(&self, wanted: &str, song: &Item) -> bool {
        let artists = objs(song.get("artists"));
        if wanted.starts_with(ARTIST) {
            return artists.iter().any(|artist| text(artist, "uri") == wanted);
        }
        let title = names::base_title(text(song, "name"));
        let names = artists.iter().map(|artist| text(artist, "name"));
        [title.as_str()]
            .into_iter()
            .chain(names)
            .any(|name| self.kept.heard.likeness(wanted, name) >= self.setting.loose_match)
    }
}

/// What a request that stopped part-way did queue, and why it stopped.
fn part(queued: &[String], asked: usize, why: &str, next: &str) -> Answer {
    let (count, asked) = (queued.len().to_string(), asked.to_string());
    let why = say("queue", why, &[]);
    let names = queued.join(", ");
    let fill = [
        ("count", &*count),
        ("asked", &asked),
        ("names", &names),
        ("why", &why),
    ];
    Answer::spotify(say("queue", "part", &fill)).note(step(next))
}

fn done(queued: &[String], asked: usize, some_there: bool) -> Answer {
    let named = FACTS.limits.named;
    let (count, asked_for) = (queued.len().to_string(), asked.to_string());
    let more = match queued.len().saturating_sub(named) {
        0 => String::new(),
        more => say("queue", "more", &[("count", &more.to_string())]),
    };
    let fewer = if queued.len() < asked {
        let new = if some_there { " new" } else { "" };
        let fill = [("count", &*count), ("new", new), ("asked", &asked_for)];
        say("queue", "fewer", &fill)
    } else {
        String::new()
    };
    let names = queued[..queued.len().min(named)].join(", ");
    let fill = [
        ("count", &*count),
        ("plural", plural(queued.len())),
        ("fewer", &fewer),
        ("named", &names),
        ("more", &more),
    ];
    Answer::spotify(say("queue", "queued", &fill)).note(say("queue", "in_queue", &[]))
}
