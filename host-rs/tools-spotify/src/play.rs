//! Plays what a request names, and checks that it plays.

use serde_json::{Value, json};

use crate::{
    api::is_true,
    facts::{FACTS, say},
    failed::{Done, Failed},
    find::{Wanted, no_match},
    names::{self, Item, obj, spoken, step, text, with_artists},
    ops::{Answer, Call, Prefix, asked, bound, line},
};

/// The name an item is called by: a track or album with its artists.
fn label(kind: &str, item: &Item) -> String {
    if matches!(kind, "track" | "album") {
        with_artists(item)
    } else {
        text(item, "name").to_owned()
    }
}

/// What to search for. Every kind but liked songs needs it.
fn query_of(args: &Item) -> Done<&str> {
    let query = asked(args, "query");
    if query.is_empty() && asked(args, "kind") != "liked" {
        return Err(Failed::operation(say("play", "say_what", &[])));
    }
    Ok(query)
}

impl Call<'_> {
    /// Finds what a request names and binds it into the arguments, so that what is played is
    /// exactly what was found and audited.
    pub async fn prepare_play(&self, args: &Item) -> Done<Item> {
        let (query, kind) = (query_of(args)?, asked(args, "kind"));
        if kind == "liked" {
            return Ok(args.clone());
        }
        let artist = asked(args, "artist").trim_matches(jarvis_tools_web::text::is_space);
        let (found, near) = if matches!(kind, "playlist" | "genre") {
            let mine = is_true(args.get("mine"));
            let found = self.find_playlist(query, mine, kind == "genre").await?;
            (found, None)
        } else {
            self.find(kind, Wanted { query, artist }).await?
        };
        let Some(found) = found else {
            let closest = near.map(|near| label(&near.kind, &near.item));
            let near = spoken(&closest.unwrap_or_default());
            let nothing = [
                ("found", "".into()),
                ("uri", "".into()),
                ("name", "".into()),
                ("near", near.into()),
            ];
            return Ok(bound(args, nothing));
        };
        let name = if found.item.contains_key("name") {
            label(&found.kind, &found.item)
        } else {
            query.to_owned()
        };
        let item = [
            ("uri", text(&found.item, "uri").into()),
            ("name", name.into()),
            ("isrc", names::isrc(&found.item).into()),
            ("found", found.kind.into()),
        ];
        Ok(bound(args, item))
    }

    pub async fn play(&self, args: &Item) -> Done<Answer> {
        let prepared;
        let args = if args.contains_key("found") {
            args
        } else {
            prepared = self.prepare_play(args).await?;
            &prepared
        };
        let query = query_of(args)?;
        if asked(args, "kind") == "liked" {
            return self.play_liked().await;
        }
        let (found, uri) = (asked(args, "found"), asked(args, "uri"));
        if found.is_empty() {
            return Ok(nothing_found(args, query));
        }
        let body = if found == "track" {
            json!({"uris": [uri]})
        } else {
            json!({"context_uri": uri})
        };
        self.start(&body).await?;
        let isrc = asked(args, "isrc");
        if !self.took(found, uri, isrc).await {
            // Spotify answers a play now and then without starting it.
            self.start(&body).await?;
            if !self.took(found, uri, isrc).await {
                let now = self.current().await.ok().filter(|now| !now.item.is_empty());
                let plays = now.map_or("nothing".into(), |now| with_artists(&now.item));
                return Ok(Answer {
                    ok: false,
                    ..Answer::spotify(spoken(&plays)).note(say(
                        "play",
                        "not_started",
                        &[("kind", found)],
                    ))
                });
            }
        }
        let note = say("play", "started", &[("kind", found)]);
        Ok(Answer::spotify(asked(args, "name")).note(note))
    }

    /// Plays saved songs in random order. A library larger than one play is read from its newest
    /// page and a few more at random places in it.
    async fn play_liked(&self) -> Done<Answer> {
        let limits = &FACTS.limits;
        let (mut tracks, total) = self.api.saved_tracks(0).await?;
        let pages = total.div_ceil(limits.saved_page).saturating_sub(1);
        let more = pages.min(limits.liked_pages - 1);
        for page in self.api.world.sample(pages, more).await {
            let offset = (page + 1) * limits.saved_page;
            tracks.extend(self.api.saved_tracks(offset).await?.0);
        }
        let mut uris: Vec<&str> = Vec::new();
        for track in &tracks {
            let uri = text(track, "uri");
            if !uris.contains(&uri) {
                uris.push(uri);
            }
        }
        if uris.is_empty() {
            let reason = say("play", "no_saved", &[]);
            return Ok(Answer::failed(line(Prefix::Failed, &reason, "")));
        }
        let count = limits.saved_page.min(uris.len());
        let picked = self.api.world.sample(uris.len(), count).await;
        let chosen: Vec<&str> = picked
            .iter()
            .filter_map(|at| uris.get(*at).copied())
            .collect();
        self.start(&json!({"uris": chosen})).await?;
        let some = if chosen.len() < total.max(uris.len()) {
            say("play", "some", &[("chosen", &chosen.len().to_string())])
        } else {
            String::new()
        };
        Ok(Answer::new(say("play", "liked", &[("some", &some)])))
    }

    /// Whether the player shows that `uri` started. One that cannot be read, or shows an ad or no
    /// track, is taken as started: only something else that plays says it did not.
    async fn took(&self, kind: &str, uri: &str, isrc: &str) -> bool {
        let mut read = false;
        for _ in 0..FACTS.limits.play_polls {
            let state = self.api.player().await.ok().flatten().unwrap_or_default();
            let item = obj(state.get("item"));
            if is_true(item.get("uri")) && text(&state, "currently_playing_type") != "ad" {
                read = true;
                let shown = if kind == "track" {
                    // A track Spotify swapped for its copy in this country is the same recording.
                    text(&item, "uri") == uri || !isrc.is_empty() && names::isrc(&item) == isrc
                } else {
                    let context = obj(state.get("context"));
                    // Spotify leaves some contexts out.
                    matches!(context.get("uri"), None | Some(Value::Null))
                        || text(&context, "uri") == uri
                };
                if shown {
                    return true;
                }
            }
            self.api.world.sleep(FACTS.limits.settle_s).await;
        }
        !read
    }
}

fn nothing_found(args: &Item, query: &str) -> Answer {
    let kind = asked(args, "kind");
    if kind == "playlist" && is_true(args.get("mine")) {
        let reason = say("play", "no_playlist", &[("query", query)]);
        return Answer::failed(line(Prefix::Failed, &reason, ""));
    }
    let (reason, near) = (
        no_match(query, asked(args, "artist"), kind),
        asked(args, "near"),
    );
    if near.is_empty() {
        return Answer::failed(line(Prefix::Failed, &reason, &step("tell")));
    }
    let reason = say("play", "nearest", &[("reason", &reason)]);
    Answer {
        ok: false,
        ..Answer::spotify(near).note(line(Prefix::Failed, &reason, &step("tell")))
    }
}
