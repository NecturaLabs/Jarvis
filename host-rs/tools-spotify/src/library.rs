//! The owner's library: what is saved, and what goes into a playlist of theirs.

use http::Method;
use jarvis_tools_web::text::{is_space, one_line};
use serde_json::{Value, json};

use crate::{
    api::{Request, is_true},
    facts::{FACTS, say},
    failed::{Done, Failed},
    names::{Item, obj, spoken, step, text, which, with_artists},
    ops::{Answer, Call, asked, bound, plural},
    player::On,
};

fn library(name: &str) -> String {
    say("library", name, &[])
}

/// Whether a playlist's ID may go into the path of a request.
fn is_id(id: &str) -> bool {
    (1..=64).contains(&id.len()) && id.bytes().all(|b| b.is_ascii_alphanumeric())
}

impl Call<'_> {
    /// The song that plays, as what a change is bound to.
    async fn playing_song(&self) -> Done<[(&'static str, Value); 2]> {
        let now = self.current().await?;
        let refusal = match now.on {
            On::Nothing => say("player", "not_playing", &[]),
            On::Ad => library("ad"),
            On::Episode => library("episode"),
            _ if !is_true(now.item.get("uri")) => library("unsaid"),
            _ => {
                let name = with_artists(&now.item);
                return Ok([
                    ("uri", text(&now.item, "uri").into()),
                    ("name", name.into()),
                ]);
            }
        };
        Err(Failed::operation(refusal))
    }

    pub async fn prepare_like(&self) -> Done<Item> {
        Ok(bound(&Item::new(), self.playing_song().await?))
    }

    pub async fn like(&self, args: &Item) -> Done<Answer> {
        let playing;
        let song = if is_true(args.get("uri")) {
            args
        } else {
            playing = self.prepare_like().await?;
            &playing
        };
        let request = Request::to("/me/library").with("uris", asked(song, "uri"));
        self.api.request(Method::PUT, request).await?;
        let name = [("name", asked(song, "name"))];
        Ok(Answer::spotify(say("library", "saved", &name)).spoken(say(
            "library",
            "saved_spoken",
            &name,
        )))
    }

    fn refuse_playlist_change(&self) -> Done<()> {
        if self.setting.playlist_changes {
            Ok(())
        } else {
            Err(Failed::operation(library("changes_off")))
        }
    }

    /// Binds a change to the song that plays and, to add it, to a playlist the owner made or may
    /// change.
    pub async fn prepare_library(&self, args: &Item) -> Done<Item> {
        let unlike = asked(args, "change") == "unlike";
        if !unlike {
            self.refuse_playlist_change()?;
        }
        let args = bound(args, self.playing_song().await?);
        if unlike {
            return Ok(args);
        }
        let said = asked(&args, "playlist").trim_matches(is_space);
        if said.is_empty() {
            return Err(Failed::operation(library("no_playlist")));
        }
        if self.api.granted(&FACTS.playlist_scopes) == Some(false) {
            let words = say("library", "old_login", &[("step", &step("login"))]);
            return Err(Failed::operation(words));
        }
        let me = self.api.my_id().await?;
        let mut mine = self.api.my_playlists().await?;
        mine.retain(|playlist| {
            let theirs = playlist.get("collaborative") == Some(&Value::Bool(true))
                || text(&obj(playlist.get("owner")), "id") == me;
            theirs && is_id(text(playlist, "id"))
        });
        let name = |playlist: &Item| text(playlist, "name").to_owned();
        let found = self.named(said, &mine, name).await;
        let found = found.map_err(|close| Failed::names(which(&close), step("which")))?;
        let Some(found) = found.and_then(|at| mine.get(at)) else {
            let some = mine.iter().take(FACTS.limits.named);
            let names: Vec<String> = some.map(|p| spoken(text(p, "name"))).collect();
            let words = if names.is_empty() {
                library("unknown_none")
            } else {
                say("library", "unknown", &[("names", &names.join(", "))])
            };
            return Err(Failed::names(words, step("which")));
        };
        let playlist = [
            ("playlist_id", text(found, "id").into()),
            ("playlist_name", text(found, "name").into()),
        ];
        Ok(bound(&args, playlist))
    }

    pub async fn change_library(&self, args: &Item) -> Done<Answer> {
        let prepared;
        let args = if is_true(args.get("uri")) {
            args
        } else {
            prepared = self.prepare_library(args).await?;
            &prepared
        };
        let (song, uri) = (spoken(asked(args, "name")), asked(args, "uri"));
        if asked(args, "change") == "unlike" {
            let request = Request::to("/me/library").with("uris", uri);
            self.api.request(Method::DELETE, request).await?;
            let name = [("name", &*song)];
            return Ok(
                Answer::spotify(say("library", "removed", &name)).spoken(say(
                    "library",
                    "removed_spoken",
                    &name,
                )),
            );
        }
        self.refuse_playlist_change()?;
        let id = asked(args, "playlist_id");
        if !is_id(id) {
            return Err(Failed::operation(library("no_playlist")));
        }
        let path = format!("/playlists/{id}/items");
        let request = Request::to(&path).body(json!({"uris": [uri]}));
        self.api.request(Method::POST, request).await?;
        let playlist = spoken(asked(args, "playlist_name"));
        let fill = [("name", &*song), ("playlist", &playlist)];
        let words = say("library", "added", &fill);
        Ok(Answer::spotify(words.clone()).spoken(words))
    }

    pub async fn list_playlists(&self) -> Done<Answer> {
        let all = self.playlists(true).await?;
        if all.is_empty() {
            return Ok(Answer::new(library("none")));
        }
        let shown = all.iter().take(FACTS.limits.playlists_listed);
        let names: Vec<String> = shown.map(listed).collect();
        let more = match all.len() - names.len() {
            0 => String::new(),
            more => say("library", "more", &[("count", &more.to_string())]),
        };
        let fill = [
            ("count", &*all.len().to_string()),
            ("plural", plural(all.len())),
            ("names", &names.join("; ")),
            ("more", &more),
        ];
        Ok(Answer::spotify(say("library", "playlists", &fill)))
    }
}

/// A playlist with how many songs it holds, when Spotify says.
fn listed(playlist: &Item) -> String {
    let name = match text(playlist, "name") {
        "" => library("unnamed"),
        name => one_line(name),
    };
    let songs = ["items", "tracks"].map(|key| playlist.get(key));
    let songs = songs.into_iter().find(|songs| is_true(*songs)).flatten();
    match obj(songs).get("total").and_then(Value::as_u64) {
        None => name,
        Some(total) => {
            let count = total.to_string();
            let plural = plural(usize::try_from(total).unwrap_or(usize::MAX));
            let fill = [("name", &*name), ("count", &count), ("plural", plural)];
            say("library", "songs", &fill)
        }
    }
}
