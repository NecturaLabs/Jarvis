//! The player: pause, resume, seek, volume, shuffle, repeat, skips and what plays now.

use http::Method;
use jarvis_tools_web::text::is_space;
use serde_json::Value;

use crate::{
    api::{Request, is_true},
    facts::{FACTS, say},
    failed::{Done, Failed, Kind},
    names::{Item, clock, obj, spoken, step, text, which, with_artists},
    ops::{Answer, Call, Prefix, asked, bound, count_of, line, on, whole},
};

const MS: i64 = 1000;
const NO_VOLUME: &str = "VOLUME_CONTROL_DISALLOW";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum On {
    Nothing,
    Ad,
    Song,
    Episode,
    /// Spotify does not say what it is.
    Unknown,
}

/// What the player is on.
#[derive(Clone)]
pub struct Current {
    pub on: On,
    pub item: Item,
    playing: bool,
    progress_ms: Option<i64>,
}

fn current(state: Option<&Item>) -> Current {
    let nothing = Current {
        on: On::Nothing,
        item: Item::new(),
        playing: false,
        progress_ms: None,
    };
    let Some(state) = state else { return nothing };
    let item = obj(state.get("item"));
    let playing = is_true(state.get("is_playing"));
    let on = if text(state, "currently_playing_type") == "ad" {
        On::Ad
    } else if item.is_empty() {
        On::Unknown
    } else if text(&item, "type") == "episode" {
        On::Episode
    } else {
        On::Song
    };
    if matches!(on, On::Ad | On::Unknown) {
        return Current {
            on,
            playing,
            ..nothing
        };
    }
    Current {
        on,
        item,
        playing,
        progress_ms: state.get("progress_ms").and_then(Value::as_i64),
    }
}

fn player(name: &str) -> String {
    say("player", name, &[])
}

/// Text and spoken sentence in one, both Jarvis's own.
fn plainly(words: String) -> Answer {
    Answer::new(words.clone()).spoken(words)
}

/// The answer to a command with no player: nothing was done.
fn nothing_playing() -> Answer {
    Answer::failed(line(Prefix::Failed, &player("not_playing"), "")).spoken(player("nothing"))
}

fn no_volume() -> String {
    say("volume", "not_here", &[])
}

#[derive(Clone, Copy)]
enum Direction {
    Next,
    Back,
}

impl Call<'_> {
    pub async fn current(&self) -> Done<Current> {
        Ok(current(self.api.player().await?.as_ref()))
    }

    /// Sends a command to the active player. With none, nothing plays and there is nothing to do.
    async fn command(&self, request: Request<'_>, done: Answer) -> Done<Answer> {
        match self.api.request(Method::PUT, request).await {
            Ok(_) => Ok(done),
            Err(failed) if failed.kind == Kind::NoDevice => Ok(nothing_playing()),
            Err(failed) => Err(failed),
        }
    }

    pub async fn pause(&self) -> Done<Answer> {
        let done = plainly(player("paused"));
        let refused = match self.command(Request::to("/me/player/pause"), done).await {
            Err(refused) if refused.status == Some(403) => refused,
            done => return done,
        };
        // Spotify refuses a pause while paused with a bare 403.
        match self.api.player().await? {
            None => Ok(nothing_playing()),
            Some(state) if !is_true(state.get("is_playing")) => {
                Ok(plainly(player("already_paused")))
            }
            Some(_) => Err(refused),
        }
    }

    /// Binds a device named to one Spotify lists.
    pub async fn prepare_resume(&self, args: &Item) -> Done<Item> {
        let said = asked(args, "device").trim_matches(is_space);
        if said.is_empty() {
            return Ok(args.clone());
        }
        let devices = self.api.devices().await?;
        let found = self.named(said, &devices, |device| device.name.clone());
        let found = found
            .await
            .map_err(|close| Failed::names(which(&close), step("which")))?;
        let Some(found) = found.and_then(|at| devices.get(at)) else {
            let names: Vec<String> = devices.iter().map(|device| spoken(&device.name)).collect();
            let words = if names.is_empty() {
                say("device", "unknown_none", &[])
            } else {
                say("device", "unknown", &[("names", &names.join(", "))])
            };
            return Err(Failed::names(words, step("which")));
        };
        let device = [
            ("device_id", found.id.clone().into()),
            ("device_name", found.name.clone().into()),
        ];
        Ok(bound(args, device))
    }

    pub async fn resume(&self, args: &Item) -> Done<Answer> {
        if is_true(args.get("device")) || is_true(args.get("device_id")) {
            return self.resume_on(args).await;
        }
        let play = || Request::to("/me/player/play");
        match self.api.request(Method::PUT, play()).await {
            Ok(_) => {}
            Err(failed) if failed.kind == Kind::NoDevice => {
                let (device, started) = self.bring_up(true).await?;
                if !started {
                    let request = play().with("device_id", device.id);
                    self.api.request(Method::PUT, request).await?;
                }
            }
            Err(failed) if failed.status == Some(403) => {
                // Spotify refuses a play while playing with a bare 403.
                let state = self.api.player().await?;
                let playing = state.is_some_and(|state| is_true(state.get("is_playing")));
                return if playing {
                    Ok(plainly(player("already_playing")))
                } else {
                    Err(failed)
                };
            }
            Err(failed) => return Err(failed),
        }
        Ok(Answer::new(player("resumed")).spoken(player("resumed_spoken")))
    }

    async fn resume_on(&self, args: &Item) -> Done<Answer> {
        let prepared;
        let args = if args.contains_key("device_id") {
            args
        } else {
            prepared = self.prepare_resume(args).await?;
            &prepared
        };
        self.api.transfer(asked(args, "device_id"), true).await?;
        let name = spoken(asked(args, "device_name"));
        let words = say("device", "playing_on", &[("name", &name)]);
        Ok(Answer::spotify(words.clone()).spoken(words))
    }

    /// Binds a seek to the exact position it goes to, inside what is playing.
    pub async fn prepare_seek(&self, args: &Item) -> Done<Item> {
        if args.contains_key("to_s") == args.contains_key("by_s") {
            return Err(Failed::operation(player("seek_one")));
        }
        let state = self.api.player().await?.unwrap_or_default();
        let item = obj(state.get("item"));
        if item.is_empty() {
            return Err(Failed::operation(player("not_playing")));
        }
        let wanted = if args.contains_key("to_s") {
            whole(args, "to_s", 0) * MS
        } else {
            whole(&state, "progress_ms", 0) + whole(args, "by_s", 0) * MS
        };
        let duration = item.get("duration_ms").and_then(Value::as_i64);
        let last = duration
            .filter(|duration| *duration > MS)
            .map(|duration| duration - MS);
        let position = last.map_or(wanted, |last| wanted.min(last)).max(0);
        let mut args = bound(args, [("position_ms", position.into())]);
        if last.is_some_and(|last| wanted > last) {
            args.insert("to_end".into(), true.into());
        }
        Ok(args)
    }

    pub async fn seek(&self, args: &Item) -> Done<Answer> {
        let prepared;
        let args = if args.contains_key("position_ms") {
            args
        } else {
            prepared = self.prepare_seek(args).await?;
            &prepared
        };
        let position = whole(args, "position_ms", 0);
        let at = clock(u64::try_from(position / MS).unwrap_or(0));
        let done = Answer::new(say("player", "moved", &[("where", &at)]));
        let request = Request::to("/me/player/seek").with("position_ms", position);
        self.command(request, done.spoken(player("moved_spoken")))
            .await
    }

    /// Sets the volume, and answers with `done` or that this device does not allow it.
    async fn volume_to(&self, percent: i64, done: String) -> Done<Answer> {
        let request = Request::to("/me/player/volume").with("volume_percent", percent);
        let shown = percent.to_string();
        match self.player_call(Method::PUT, request).await {
            Ok(()) => Ok(Answer::new(done).spoken(say("volume", "spoken", &[("percent", &shown)]))),
            Err(failed)
                if failed.status == Some(403)
                    && (failed.reason == NO_VOLUME
                        || failed.words.contains("control device volume")) =>
            {
                Ok(Answer::failed(line(Prefix::Failed, &no_volume(), "")))
            }
            Err(failed) => Err(failed),
        }
    }

    pub async fn set_volume(&self, args: &Item) -> Done<Answer> {
        let percent = whole(args, "percent", 0);
        let done = say("volume", "set", &[("percent", &percent.to_string())]);
        self.volume_to(percent, done).await
    }

    /// Binds a change of the volume to the exact level it sets.
    pub async fn prepare_volume(&self, args: &Item) -> Done<Item> {
        let Some(state) = self.api.player().await? else {
            return Err(Failed::operation(player("not_playing")));
        };
        let device = obj(state.get("device"));
        if device.get("supports_volume") == Some(&Value::Bool(false)) {
            return Err(Failed::operation(no_volume()));
        }
        let Some(current) = device.get("volume_percent").and_then(Value::as_i64) else {
            return Err(Failed::operation(say("volume", "unsaid", &[])));
        };
        let target = (current + whole(args, "delta", 0)).clamp(0, 100);
        let level = [("current", current.into()), ("target", target.into())];
        Ok(bound(args, level))
    }

    pub async fn change_volume(&self, args: &Item) -> Done<Answer> {
        let prepared;
        let args = if args.contains_key("target") {
            args
        } else {
            prepared = self.prepare_volume(args).await?;
            &prepared
        };
        let (from, to) = (whole(args, "current", 0), whole(args, "target", 0));
        let fill = [("current", &*from.to_string()), ("target", &to.to_string())];
        self.volume_to(to, say("volume", "changed", &fill)).await
    }

    pub async fn shuffle(&self, args: &Item) -> Done<Answer> {
        let wanted = is_true(args.get("on"));
        let request = Request::to("/me/player/shuffle").with("state", wanted);
        self.player_call(Method::PUT, request).await?;
        let fill = [("on", on(wanted))];
        Ok(Answer::new(say("player", "shuffle", &fill)).spoken(say(
            "player",
            "shuffle_spoken",
            &fill,
        )))
    }

    pub async fn repeat(&self, args: &Item) -> Done<Answer> {
        let mode = asked(args, "mode");
        let spoken = match mode {
            "off" => "repeat_off",
            "track" => "repeat_track",
            _ => "repeat_context",
        };
        let request = Request::to("/me/player/repeat").with("state", mode);
        self.player_call(Method::PUT, request).await?;
        Ok(Answer::new(say("player", "repeat", &[("mode", mode)])).spoken(player(spoken)))
    }

    pub async fn next(&self, args: &Item) -> Done<Answer> {
        self.skip(count_of(args), Direction::Next).await
    }

    pub async fn previous(&self, args: &Item) -> Done<Answer> {
        self.skip(count_of(args), Direction::Back).await
    }

    /// Sends one request per track, then says what plays.
    async fn skip(&self, count: usize, direction: Direction) -> Done<Answer> {
        let (path, one, many) = match direction {
            Direction::Next => ("/me/player/next", "one", "many"),
            Direction::Back => ("/me/player/previous", "back_one", "back"),
        };
        let words = |name| say("skip", name, &[("count", &count.to_string())]);
        let said = words(if count == 1 { one } else { many });
        let before = self.current().await.ok();
        for skipped in 0..count {
            let why = match self.api.request(Method::POST, Request::to(path)).await {
                Ok(_) => continue,
                Err(failed) if failed.kind == Kind::NoDevice => {
                    if skipped == 0 {
                        return Ok(nothing_playing());
                    }
                    "away"
                }
                Err(failed) if skipped == 0 => return Err(failed),
                Err(failed) if failed.kind == Kind::Uncertain => "maybe",
                Err(_) => "failed",
            };
            return Ok(stopped(direction, skipped, count, why));
        }
        let spoken = match direction {
            Direction::Back if count == 1 => words("back_spoken"),
            _ => said.clone(),
        };
        Ok(self
            .after_skip(before.as_ref(), &said, spoken, direction)
            .await)
    }

    /// What the player shows once a skip has shown. Spotify updates a moment after it.
    async fn settled(&self, before: &str) -> Option<Current> {
        let mut seen = None;
        for _ in 0..FACTS.limits.skip_polls {
            self.api.world.sleep(FACTS.limits.settle_s).await;
            let Ok(now) = self.current().await else {
                continue;
            };
            let uri = text(&now.item, "uri");
            let arrived = !uri.is_empty() && uri != before;
            seen = Some(now);
            if arrived {
                break;
            }
        }
        seen
    }

    /// Says which track plays after a skip that was sent, or why that is not known.
    async fn after_skip(
        &self,
        before: Option<&Current>,
        said: &str,
        spoken_words: String,
        direction: Direction,
    ) -> Answer {
        let was = before.map_or("", |before| text(&before.item, "uri"));
        let words = |name, said: &str| say("skip", name, &[("said", said)]);
        let now = match self.settled(was).await {
            Some(now) if now.on == On::Ad => {
                return Answer::new(words("ad", said)).spoken(words("ad_spoken", &spoken_words));
            }
            Some(now) if is_true(now.item.get("uri")) => now,
            _ => return Answer::new(words("unread", said)).spoken(spoken_words),
        };
        if text(&now.item, "uri") == was {
            let progress = (now.progress_ms, before.and_then(|b| b.progress_ms));
            let earlier = matches!(progress, (Some(now), Some(before)) if now < before);
            let text = if earlier && matches!(direction, Direction::Back) {
                // Spotify starts a track again that is a few seconds in.
                let reason = words("restarted", "");
                line(Prefix::Failed, &reason, &words("restarted_step", ""))
            } else {
                line(Prefix::Uncertain, &words("same", ""), &step("tell"))
            };
            return Answer::failed(text).acted();
        }
        let names = with_artists(&now.item);
        let arrived = match direction {
            Direction::Next => "arrived",
            Direction::Back => "arrived_back",
        };
        let arrived = say("skip", arrived, &[("name", &spoken(&names))]);
        Answer::spotify(names)
            .spoken(arrived)
            .note(words("note", said))
    }

    pub async fn now_playing(&self, args: &Item) -> Done<Answer> {
        let more = is_true(args.get("more"));
        let answer = playing(self.api.player().await?.as_ref(), more);
        if !more {
            return Ok(answer);
        }
        let queued = self.api.queue().await?.1;
        let next = queued.iter().take(FACTS.limits.up_next).map(with_artists);
        let queued = or(next.collect(), "; ", "nothing_queued");
        let devices = self.api.devices().await?.into_iter().map(|device| {
            if device.is_active {
                say("player", "active", &[("name", &device.name)])
            } else {
                device.name
            }
        });
        let devices = or(devices.collect(), ", ", "no_devices");
        let fill = [("queued", &*queued), ("devices", &devices)];
        Ok(Answer {
            text: answer.text + &say("player", "more", &fill),
            outside: true,
            ..answer
        })
    }
}

fn or(names: Vec<String>, between: &str, none: &str) -> String {
    if names.is_empty() {
        player(none)
    } else {
        names.join(between)
    }
}

/// A skip that stopped part-way: the tracks it moved by did move.
fn stopped(direction: Direction, skipped: usize, count: usize, why: &str) -> Answer {
    let verb = match direction {
        Direction::Next => "skipped",
        Direction::Back => "went back",
    };
    let why = say("skip", why, &[]);
    let fill = [
        ("verb", verb),
        ("skipped", &skipped.to_string()),
        ("count", &count.to_string()),
        ("why", &why),
    ];
    let reason = say("skip", "part", &fill);
    Answer::failed(line(Prefix::Stopped, &reason, &step("no_retry"))).acted()
}

/// Describes what is playing: the device, volume and shuffle only with `more`.
fn playing(state: Option<&Item>, more: bool) -> Answer {
    let now = current(state);
    let (what, said) = match now.on {
        On::Nothing => return plainly(player("nothing")),
        On::Ad => return plainly(player("ad")),
        On::Unknown => {
            let status = if now.playing { "playing" } else { "paused" };
            return Answer::new(say("player", "unknown", &[("status", status)]))
                .spoken(player("unknown_spoken"));
        }
        On::Episode => {
            let show = obj(now.item.get("show"));
            let fill = [
                ("title", text(&now.item, "name")),
                ("show", text(&show, "name")),
            ];
            (
                say("player", "episode", &fill),
                say("player", "episode_spoken", &fill),
            )
        }
        On::Song => {
            let (name, album) = (with_artists(&now.item), obj(now.item.get("album")));
            let what = if is_true(album.get("name")) {
                let fill = [("name", &*name), ("album", text(&album, "name"))];
                say("player", "album", &fill)
            } else {
                name.clone()
            };
            (what, name)
        }
    };
    let (status, aloud) = if now.playing {
        ("playing", "playing_spoken")
    } else {
        ("paused_on", "paused_spoken")
    };
    let mut words = say("player", status, &[("what", &what)]);
    if more && let Some(state) = state {
        let device = obj(state.get("device"));
        let volume = device.get("volume_percent").and_then(Value::as_i64);
        let volume = volume.map_or(String::new(), |percent| {
            say(
                "player",
                "device_volume",
                &[("percent", &percent.to_string())],
            )
        });
        let fill = [
            ("name", text(&device, "name")),
            ("volume", &volume),
            ("on", on(is_true(state.get("shuffle_state")))),
        ];
        words += &say("player", "device", &fill);
    }
    Answer::spotify(words).spoken(say("player", aloud, &[("what", &said)]))
}
