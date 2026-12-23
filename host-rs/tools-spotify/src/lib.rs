//! What Jarvis does on Spotify.
//!
//! [`Spotify::call`] answers one step of one operation: `prepare` finds what a request names, so
//! that it can be judged and audited, and `run` does it. What an account's requests share, such as
//! its library and what was queued lately, is in a [`Session`] of its own.

pub mod api;
pub mod consent;
pub mod facts;
pub mod failed;
mod find;
pub mod heard;
mod library;
pub mod log;
pub mod names;
mod net;
mod ops;
mod play;
mod player;
mod queue;
pub mod tokens;
pub mod world;

use std::{
    pin::pin,
    sync::{Arc, Mutex, PoisonError},
};

use jarvis_system::until::Until;
use jarvis_tools_web::{
    client::{Client, Kept},
    wire::{Later, Wire},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use tokio::sync::OnceCell;

use crate::{
    api::{Api, Blocked, is_true},
    failed::{Done, Failed},
    names::{Item, text},
    ops::{Answer, Call, Remembered, Sent},
    tokens::{Login, Refreshing, Tokens},
    world::World,
};
pub use ops::Setting;

/// What every call says beside its arguments.
#[derive(Deserialize)]
pub struct Given {
    #[serde(flatten)]
    pub login: Login,
    #[serde(flatten)]
    pub setting: Setting,
    /// Until when a command may be sent for this call. Without it, it is too late.
    #[serde(default)]
    pub until: Until,
    /// What the caller knows of earlier calls, also from before this program started.
    #[serde(default)]
    pub before: Memory,
}

/// Who a call is made for. It can be asked back while the call runs.
pub trait Caller: Send + Sync {
    /// Says how names sound, as phonemes, in their order. "" is a name that has no sound, and `None`
    /// one whose sound could not be worked out this time.
    fn sounds(&self, names: Vec<String>) -> Later<'_, Vec<Option<String>>>;
    /// Takes what holds later requests back. When it is done the caller has it, even if this program
    /// ends at once.
    fn keep(&self, memory: &Memory) -> Later<'_, ()>;
    /// Whether a new login may still be saved: asked once it is there, which can take a while.
    fn may_save(&self) -> Later<'_, bool>;
}

/// What holds requests back, in seconds from now.
#[derive(Clone, Default, Deserialize, Serialize)]
pub struct Memory {
    /// For how long Spotify allows no request, and whether its quota is why.
    pub blocked: Option<(f64, bool)>,
    /// What was queued lately: what makes the song the same, how long ago, and its length.
    pub queued: Vec<(String, f64, f64)>,
}

#[derive(Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Step {
    Prepare,
    Run,
}

/// One account at work for one conversation: its login, its connections and what it remembers.
struct Account {
    login: Login,
    api: Api,
    kept: Remembered,
}

/// What a caller's requests share. Two callers share nothing.
#[derive(Default)]
pub struct Session(Mutex<Option<Arc<Account>>>);

pub struct Spotify {
    client: Client,
    world: Arc<dyn World>,
    refreshing: Refreshing,
    finished: OnceCell<()>,
}

/// A call this crate cannot answer: the caller asked for something it does not know.
#[derive(Debug, PartialEq, Eq)]
pub struct Unknown;

/// How a call ended: the arguments to run it with, an answer, or what went wrong.
#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum Ended {
    Args(Item),
    Answer(Answer),
    /// The owner's artists after their library was loaded, or `None` when no part of it came.
    Artists(Option<Vec<String>>),
    Failed(Failed),
}

impl Spotify {
    pub fn new(wire: Arc<dyn Wire>, world: Arc<dyn World>) -> Self {
        Self {
            // Spotify's two addresses are fixed, so this PC's own networks are not asked about.
            client: Client::new(wire, "/nonexistent"),
            world,
            refreshing: Refreshing::default(),
            finished: OnceCell::new(),
        }
    }

    /// Whether `name` is a call of this crate's.
    pub fn knows(name: &str) -> bool {
        NAMES.contains(&name)
    }

    /// Waits for refreshes under way, and lets none begin after that. A login whose new refresh token
    /// is not saved is lost, so a program must not end before this does. It may be asked for again.
    pub async fn finish(&self) {
        let last = async || std::mem::forget(self.refreshing.clone().write_owned().await);
        self.finished.get_or_init(last).await;
    }

    fn account(&self, session: &Session, login: &Login) -> Arc<Account> {
        let mut held = session.0.lock().unwrap_or_else(PoisonError::into_inner);
        if let Some(account) = held.as_ref().filter(|account| account.login == *login) {
            return account.clone();
        }
        let client = self.client.keeping(&Kept::default());
        let tokens = Tokens::new(
            login.clone(),
            client.clone(),
            self.world.clone(),
            self.refreshing.clone(),
        );
        let account = Arc::new(Account {
            login: login.clone(),
            api: Api::new(tokens, client, self.world.clone()),
            kept: Remembered::default(),
        });
        *held = Some(account.clone());
        account
    }

    /// Does one step of an operation. The answer holds what the caller must remember in case this
    /// program ends.
    pub async fn call(
        &self,
        session: &Session,
        name: &str,
        step: Step,
        args: &Item,
        given: &Value,
        caller: &dyn Caller,
    ) -> Result<Value, Unknown> {
        if !Self::knows(name) {
            return Err(Unknown);
        }
        let given = Given::deserialize(given).map_err(|_| Unknown)?;
        let account = self.account(session, &given.login);
        account.recall(&given.before).await;
        let api = account.api.until(given.until);
        let call = Call {
            api: &api,
            setting: &given.setting,
            caller,
            kept: &account.kept,
        };
        let work = async {
            match (name, step) {
                (REFRESH, _) => call.refresh().await.map(Ended::Artists),
                (SIGN_IN, _) => call.sign_in(args).await.map(Ended::Answer),
                (_, Step::Prepare) => call.prepare(name, args).await.map(Ended::Args),
                (_, Step::Run) => call.run(name, args).await.map(Ended::Answer),
            }
        };
        let mut work = pin!(work);
        let ended = loop {
            tokio::select! {
                biased;
                ended = &mut work => break ended.unwrap_or_else(Ended::Failed),
                () = api.changed.notified() => call.keep().await,
            }
        };
        let mut said = serde_json::to_value(ended).map_err(|_| Unknown)?;
        said["kept"] = json!(call.remembers().await);
        Ok(said)
    }
}

const REFRESH: &str = "spotify_refresh";
pub const SIGN_IN: &str = "spotify_sign_in";
const NAMES: [&str; 17] = [
    REFRESH,
    SIGN_IN,
    "spotify_play",
    "spotify_pause",
    "spotify_resume",
    "spotify_seek",
    "spotify_next",
    "spotify_previous",
    "spotify_set_volume",
    "spotify_change_volume",
    "spotify_shuffle",
    "spotify_repeat",
    "spotify_queue",
    "spotify_like",
    "spotify_library",
    "spotify_playlists",
    "spotify_now_playing",
];

impl Account {
    async fn recall(&self, before: &Memory) {
        let now = self.api.world.now().await;
        if let Some((seconds, quota)) = before.blocked {
            let until = now + seconds;
            self.api.also_blocked(Blocked { until, quota });
        }
        let mut recent = self.kept.recent();
        for (id, age, length) in &before.queued {
            let sent = Sent {
                at: now - age,
                length: *length,
            };
            let known = recent.entry(id.clone()).or_insert(sent);
            if known.at < sent.at {
                *known = sent;
            }
        }
    }
}

impl Call<'_> {
    /// Tells the caller what holds later requests back, and waits until it has it.
    async fn keep(&self) {
        let memory = self.remembers().await;
        self.caller.keep(&memory).await;
    }

    async fn remembers(&self) -> Memory {
        let now = self.api.world.now().await;
        let blocked = self.api.blocked();
        let left = blocked.until - now;
        let recent = self.kept.recent();
        Memory {
            blocked: (left > 0.0).then_some((left, blocked.quota)),
            queued: recent
                .iter()
                .map(|(id, sent)| (id.clone(), now - sent.at, sent.length))
                .collect(),
        }
    }

    async fn prepare(&self, name: &str, args: &Item) -> Done<Item> {
        match name {
            "spotify_play" => self.prepare_play(args).await,
            "spotify_resume" => self.prepare_resume(args).await,
            "spotify_seek" => self.prepare_seek(args).await,
            "spotify_change_volume" => self.prepare_volume(args).await,
            "spotify_like" => self.prepare_like().await,
            "spotify_library" => self.prepare_library(args).await,
            _ => Ok(args.clone()),
        }
    }

    async fn run(&self, name: &str, args: &Item) -> Done<Answer> {
        match name {
            "spotify_play" => self.play(args).await,
            "spotify_pause" => self.pause().await,
            "spotify_resume" => self.resume(args).await,
            "spotify_seek" => self.seek(args).await,
            "spotify_next" => self.next(args).await,
            "spotify_previous" => self.previous(args).await,
            "spotify_set_volume" => self.set_volume(args).await,
            "spotify_change_volume" => self.change_volume(args).await,
            "spotify_shuffle" => self.shuffle(args).await,
            "spotify_repeat" => self.repeat(args).await,
            "spotify_queue" => self.queue(args).await,
            "spotify_like" => self.like(args).await,
            "spotify_library" => self.change_library(args).await,
            "spotify_playlists" => self.list_playlists().await,
            _ => self.now_playing(args).await,
        }
    }

    /// Saves the login that a finished consent page grants, over any older one.
    async fn sign_in(&self, args: &Item) -> Done<Answer> {
        let form = ["code", "callback", "verifier"].map(|key| text(args, key));
        self.api.sign_in(form, self.caller.may_save()).await?;
        Ok(Answer::new(""))
    }

    /// Loads the owner's library ahead of the requests that need it, with how its names sound.
    async fn refresh(&self) -> Done<Option<Vec<String>>> {
        self.api.tokens.access(false).await?;
        let (library, loaded) = self.api.load_library().await?;
        if !loaded {
            return Ok(None);
        }
        let named = |item: &Item| is_true(item.get("name")).then(|| text(item, "name").to_owned());
        let names = library.items().filter_map(|(_, item)| named(item));
        self.kept.heard.learn(self.caller, names.collect()).await;
        let mut artists: Vec<String> = Vec::new();
        for name in library.artists.iter().filter_map(named) {
            if !artists.contains(&name) {
                artists.push(name);
            }
        }
        Ok(Some(artists))
    }
}
