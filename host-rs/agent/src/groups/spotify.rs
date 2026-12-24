//! The tools of Spotify (`spotify/rustspotify.py`). The toolbox does each whole, and asks meanwhile how
//! names sound. What holds later requests back, a limit of Spotify's and what was queued lately, is
//! told as it changes and said again with the next call.

use std::{
    collections::HashMap,
    sync::{Arc, LazyLock, Mutex, PoisonError},
    time::{Duration, Instant},
};

use jarvis_gate::{Args, OwnerOnly};
use jarvis_services::Place;
use jarvis_tools_spotify::Memory;
use jarvis_tools_web::wire::Later;
use rustix::time::{ClockId, clock_gettime};
use serde_json::{Map, Value, json};

use crate::tool::{Answers, Asked, Done, Failed, Group, How, OWN};

const LIBRARY: &str = "spotify_library";
/// Every request has a limit of its own in the toolbox. This is for a call that hangs.
const WITHIN: Duration = Duration::from_secs(180);

static SAID: LazyLock<Value> = LazyLock::new(|| {
    serde_json::from_str(include_str!("../../../../contracts/spotify.json")).expect("its words")
});

/// What is said of Spotify, by the names in `contracts/spotify.json`.
fn said(part: &str, name: &str) -> String {
    let words = &SAID["said"][part][name];
    words.as_str().unwrap_or_default().to_owned()
}

pub struct Music {
    /// Named by its login: every conversation and mode uses the one account.
    session: String,
    /// The settings and the login, as the toolbox takes them.
    given: Value,
    may_others_change: bool,
    held: Arc<Held>,
}

/// What holds later requests back, and when it was told.
#[derive(Default)]
struct Held(Mutex<Option<(Memory, Instant)>>);

impl Held {
    /// What is held back for a login.
    fn of(login: &str) -> Arc<Self> {
        static ALL: LazyLock<Mutex<HashMap<String, Arc<Held>>>> = LazyLock::new(Mutex::default);
        let mut all = ALL.lock().unwrap_or_else(PoisonError::into_inner);
        all.entry(login.into()).or_default().clone()
    }

    /// The same as of now.
    fn now(&self) -> Memory {
        let held = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        let Some((memory, told)) = held.as_ref() else {
            return Memory::default();
        };
        let past = told.elapsed().as_secs_f64();
        let left = |(seconds, is_quota): (f64, bool)| (seconds - past, is_quota);
        let aged = |(song, ago, length): &(String, f64, f64)| (song.clone(), ago + past, *length);
        Memory {
            blocked: memory.blocked.map(left).filter(|(left, _)| *left > 0.0),
            queued: memory.queued.iter().map(aged).collect(),
        }
    }

    fn keep(&self, memory: Memory) {
        let mut held = self.0.lock().unwrap_or_else(PoisonError::into_inner);
        *held = Some((memory, Instant::now()));
    }
}

impl Music {
    pub fn new(values: &Map<String, Value>, place: &Place) -> Self {
        let set = &values["spotify"];
        let names = [
            "client_id",
            "device_name",
            "close_match",
            "loose_match",
            "queue_max",
            "search_pages",
            "library_refresh_s",
            "playlist_changes",
        ];
        let mut given: Value = names
            .iter()
            .map(|name| ((*name).to_owned(), set[*name].clone()))
            .collect();
        let login = format!("{}/spotify-token.json", place.live_state());
        given["file"] = (*login).into();
        Self {
            session: format!("spotify-{login}"),
            given,
            may_others_change: set["playlist_changes_by_others"] == true,
            held: Held::of(&login),
        }
    }

    fn is_change(asked: &Asked<'_>) -> bool {
        asked.tool.name == LIBRARY && asked.args.get("change").is_none_or(|it| it != "unlike")
    }

    /// Only the user's own request, made now, changes a playlist, unless they let others.
    fn may_change(&self, asked: &Asked<'_>) -> Result<(), Failed> {
        if self.given["playlist_changes"] != true {
            return Err(Failed::new(How::Failed, said("library", "changes_off")));
        }
        let rule = OwnerOnly {
            action: "change a playlist".into(),
            allow_delegated: false,
            allow_scheduled: false,
            allow_overlap: false,
            allowed_outside: None,
        };
        if self.may_others_change {
            return Ok(());
        }
        asked.moment.allows(&rule)
    }

    /// Has one step done, and takes what it says of later requests.
    fn step(&self, asked: &Asked<'_>, step: &str) -> Result<Value, Failed> {
        if Self::is_change(asked) {
            self.may_change(asked)?;
        }
        let mut setting = self.given.clone();
        let now = clock_gettime(ClockId::Boottime);
        let now = Duration::try_from(now).unwrap_or_default();
        // No command is sent after this, long before nobody waits for the answer any more.
        setting["until"] = (now + WITHIN / 2).as_secs_f64().into();
        setting["before"] = json!(self.held.now());
        let args = json!({"step": step, "args": asked.args});
        let asks = Asks(self.held.clone());
        let answer = asked
            .desk
            .ask(&asked.tool.name, args, setting, WITHIN, &self.session, asks);
        let told = if step == "run" && asked.tool.side_effect {
            answer.done(&said("request", "uncertain"))?
        } else {
            answer.read(&said("request", "slow"))?
        };
        if let Ok(kept) = serde_json::from_value(told["kept"].clone()) {
            self.held.keep(kept);
        }
        match told.get("failed").filter(|failed| !failed.is_null()) {
            Some(failed) => Err(failure(failed)),
            None => Ok(told),
        }
    }
}

fn origin(said: &Value) -> &'static str {
    if said["outside"] == true {
        "spotify"
    } else {
        OWN
    }
}

fn failure(failed: &Value) -> Failed {
    let text = |name: &str| failed[name].as_str().unwrap_or_default().to_owned();
    if failed["kind"] == "uncertain" {
        return Failed::new(How::Uncertain, text("text"));
    }
    Failed::new(How::Failed, text("text")).said_by(origin(failed), text("note"))
}

impl Group for Music {
    fn has(&self, tool: &str) -> bool {
        tool.starts_with("spotify_")
    }

    fn prepare(&self, asked: &Asked<'_>) -> Result<Args, Failed> {
        if !asked.tool.prepares {
            return Ok(asked.args.clone());
        }
        let mut told = self.step(asked, "prepare")?;
        match told["args"].take() {
            Value::Object(args) => Ok(args),
            _ => Err(Failed::new(How::Failed, said("request", "failed"))),
        }
    }

    fn run(&self, asked: &Asked<'_>) -> Result<Done, Failed> {
        let answer = &self.step(asked, "run")?["answer"];
        let text = |name: &str| answer[name].as_str().unwrap_or_default().to_owned();
        Ok(Done {
            origin: origin(answer).into(),
            is_ok: answer["ok"] == true,
            spoken: text("spoken"),
            has_acted: answer["acted"] == true,
            note: text("note"),
            ..Done::of(text("text"))
        })
    }
}

/// Answers what a call of Spotify asks back. How names sound is not known, so their spelling counts.
struct Asks(Arc<Held>);

impl Answers for Asks {
    fn keep(&self, memory: &Memory) -> Later<'_, ()> {
        self.0.keep(memory.clone());
        Box::pin(async {})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_limit_of_spotify_holds_for_every_conversation_of_its_login() {
        let limited = Memory {
            blocked: Some((60.0, false)),
            ..Memory::default()
        };
        Held::of("/one/login").keep(limited);
        assert!(Held::of("/one/login").now().blocked.is_some());
        assert!(Held::of("/another/login").now().blocked.is_none());
    }
}
