//! The tools of Spotify (`spotify/rustspotify.py`). The toolbox does each whole, and asks meanwhile how
//! names sound, which the speech service knows. What holds later requests back, a limit of Spotify's and what was queued lately, is
//! told as it changes and said again with the next call.

use std::{
    collections::HashMap,
    path::Path,
    sync::{Arc, LazyLock, Mutex, PoisonError, Weak},
    time::{Duration, Instant},
};

use jarvis_gate::{Args, OwnerOnly};
use jarvis_services::Place;
use jarvis_speech::Client;
use jarvis_system::scope::Stop;
use jarvis_toolbox::{Call, Toolbox};
use jarvis_tools_spotify::Memory;
use jarvis_tools_web::wire::Later;
use rustix::time::{ClockId, clock_gettime};
use serde_json::{Map, Value, json};
use tokio::{task::JoinHandle, time::sleep};

use crate::tool::{Answers, Asked, Done, Failed, Group, How, OWN, beside};

const LIBRARY: &str = "spotify_library";
/// Every request has a limit of its own in the toolbox. This is for a call that hangs.
const WITHIN: Duration = Duration::from_secs(180);
const REFRESH: &str = "spotify_refresh";
/// After a first failure, and between two looks for a login.
const RETRY: Duration = Duration::from_secs(60);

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
    speech: Arc<Client>,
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
    pub fn new(values: &Map<String, Value>, place: &Place, speech: Arc<Client>) -> Self {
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
            speech,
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

    /// What the toolbox must know for a call that begins now.
    fn setting(&self) -> Value {
        let mut setting = self.given.clone();
        let now = clock_gettime(ClockId::Boottime);
        let now = Duration::try_from(now).unwrap_or_default();
        // No command is sent after this, long before nobody waits for the answer any more.
        setting["until"] = (now + WITHIN / 2).as_secs_f64().into();
        setting["before"] = json!(self.held.now());
        setting
    }

    fn asks(&self) -> Asks {
        Asks {
            held: self.held.clone(),
            speech: self.speech.clone(),
        }
    }

    /// Loads the login and the library, with how its names sound, so that no request waits for them: now
    /// and once in each period. A failure is tried again after a minute, then after two, four and so on up
    /// to a period, but an expired login only a new one mends. Without a login it waits until there is one.
    /// The voice service, which does the same for its hint, says in the log what goes wrong.
    async fn stays_warm(self, toolbox: Weak<Toolbox>) {
        let period = self.given["library_refresh_s"].as_f64().unwrap_or(3600.0);
        let (period, mut delay) = (Duration::from_secs_f64(period), RETRY);
        loop {
            let login = self.given["file"].as_str().unwrap_or_default();
            if !Path::new(login).exists() {
                delay = RETRY;
                sleep(RETRY).await;
                continue;
            }
            let call = Call {
                request: String::new(),
                session: self.session.clone(),
                name: REFRESH.into(),
                args: json!({"step": "run", "args": {}}),
                setting: self.setting(),
            };
            let Some(toolbox) = toolbox.upgrade() else {
                return;
            };
            let running = toolbox.begin(call, &Stop::default(), beside(self.asks()));
            drop(toolbox);
            let said = tokio::time::timeout(WITHIN, running).await;
            let said = said.ok().and_then(Result::ok).unwrap_or_default();
            if said["artists"].is_array() || said["failed"]["kind"] == "expired" {
                delay = RETRY;
                sleep(period).await;
            } else {
                sleep(delay.min(period)).await;
                delay = period.min(delay * 2);
            }
        }
    }

    /// Has one step done, and takes what it says of later requests.
    fn step(&self, asked: &Asked<'_>, step: &str) -> Result<Value, Failed> {
        if Self::is_change(asked) {
            self.may_change(asked)?;
        }
        let args = json!({"step": step, "args": asked.args});
        let (setting, asks) = (self.setting(), self.asks());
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

/// Answers what a call of Spotify asks back.
struct Asks {
    held: Arc<Held>,
    speech: Arc<Client>,
}

impl Answers for Asks {
    fn sounds(&self, names: Vec<String>) -> Later<'_, Vec<Option<String>>> {
        Box::pin(async move { self.speech.sounds(&names).await })
    }

    fn keep(&self, memory: &Memory) -> Later<'_, ()> {
        self.held.keep(memory.clone());
        Box::pin(async {})
    }
}

/// Keeps the user's library ready for as long as this is held.
pub struct Warm(JoinHandle<()>);

impl Warm {
    /// Nothing where Spotify is not set up.
    pub fn of(
        values: &Map<String, Value>,
        place: &Place,
        speech: Arc<Client>,
        toolbox: &Arc<Toolbox>,
    ) -> Option<Self> {
        if values["spotify"]["client_id"] == "" {
            return None;
        }
        let music = Music::new(values, place, speech);
        let task = music.stays_warm(Arc::downgrade(toolbox));
        Some(Self(toolbox.tasks().spawn(task)))
    }
}

impl Drop for Warm {
    fn drop(&mut self) {
        self.0.abort();
    }
}

#[cfg(test)]
mod tests {
    use jarvis_speech::Talk;
    use tokio::net::UnixListener;

    use super::*;

    #[tokio::test]
    async fn the_speech_service_knows_how_names_sound() {
        let folder = tempfile::tempdir().unwrap();
        let socket = folder.path().join("speech.sock");
        let asks = Asks {
            held: Held::of("/a/login"),
            speech: Client::new(socket.clone(), "tool", folder.path(), &json!({})),
        };
        let names = vec!["Phlox".to_owned(), "Daze".to_owned()];
        assert_eq!(asks.sounds(names.clone()).await, [None, None]);

        let service = UnixListener::bind(socket).unwrap();
        tokio::spawn(async move {
            let (socket, _) = service.accept().await.unwrap();
            let mut talk = Talk::from(socket);
            talk.answer().await.unwrap();
            talk.say(json!({"hello": "jarvis-speech", "version": 1}), &[])
                .await
                .unwrap();
            let (asked, _) = talk.answer().await.unwrap();
            assert_eq!(asked["names"], json!(["Phlox", "Daze"]));
            let sounds = json!({"id": asked["id"], "done": true, "sounds": ["flɑks", "deɪz"]});
            talk.say(sounds, &[]).await.unwrap();
        });
        let sounds = asks.sounds(names).await;
        assert_eq!(sounds, [Some("flɑks".into()), Some("deɪz".into())]);
    }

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
