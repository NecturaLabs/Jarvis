//! Spotify's Web API: what is asked, what is asked again and what never is.
//!
//! A command whose result is unknown fails as uncertain and is never sent twice. A read is made
//! again once. After a 429 nothing is sent before Spotify allows it.

use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use http::{Method, header};
use jarvis_system::until::Until;
use jarvis_tools_web::{
    client::{Client, text_of},
    service, text,
};
use jiff::{Timestamp, fmt::rfc2822, tz::TimeZone};
use serde_json::{Map, Value};
use tokio::sync::Notify;

use crate::{
    facts::{FACTS, say},
    failed::{Done, Failed, Kind},
    log,
    names::{self, Item, obj, objs},
    net::{self, Letter, Lost, Said},
    tokens::Tokens,
    world::World,
};

const NO_DEVICE: &str = "NO_ACTIVE_DEVICE";
const QUOTA: &str = "QUOTA_EXCEEDED";
/// Of a 403 whose reason is a bare "UNKNOWN", the message alone says what was wrong.
const RESTRICTED: &str = "restriction violated";

/// A Spotify Connect device.
#[derive(Clone, Debug)]
pub struct Device {
    pub id: String,
    pub name: String,
    pub kind: String,
    pub is_active: bool,
}

/// Until when nothing is sent, on the world's clock, and whether the quota is why.
#[derive(Clone, Copy, Default)]
pub struct Blocked {
    pub until: f64,
    pub quota: bool,
}

/// The owner's own artists, tracks and albums, the most played first.
#[derive(Clone, Default)]
pub struct Library {
    pub artists: Vec<Item>,
    pub tracks: Vec<Item>,
    pub albums: Vec<Item>,
}

impl Library {
    /// Every item with its kind, in the order in which equals win.
    pub fn items(&self) -> impl Iterator<Item = (&'static str, &Item)> {
        let artists = self.artists.iter().map(|item| ("artist", item));
        let tracks = self.tracks.iter().map(|item| ("track", item));
        artists
            .chain(tracks)
            .chain(self.albums.iter().map(|item| ("album", item)))
    }
}

#[derive(Default)]
struct Kept {
    blocked: Blocked,
    my_id: String,
    parts: std::collections::HashMap<String, Vec<Item>>,
    library: Option<Arc<Library>>,
    loaded_at: Option<f64>,
    /// After a load in which every part failed, nothing is asked before this.
    retry_after: f64,
}

/// What one account's calls share, and until when this one may change something.
#[derive(Clone)]
pub struct Api {
    pub tokens: Tokens,
    client: Client,
    pub world: Arc<dyn World>,
    /// Told when what must outlive this program changes.
    pub changed: Arc<Notify>,
    kept: Arc<Mutex<Kept>>,
    until: Until,
}

/// One request, by its path below the API.
#[derive(Clone, Default)]
pub struct Request<'a> {
    pub path: &'a str,
    pub query: Vec<(&'a str, String)>,
    pub body: Option<Value>,
}

impl<'a> Request<'a> {
    pub fn to(path: &'a str) -> Self {
        Self {
            path,
            ..Self::default()
        }
    }

    pub fn with(mut self, key: &'a str, value: impl ToString) -> Self {
        self.query.push((key, value.to_string()));
        self
    }

    pub fn body(mut self, body: Value) -> Self {
        self.body = Some(body);
        self
    }
}

impl Api {
    pub fn new(tokens: Tokens, client: Client, world: Arc<dyn World>) -> Self {
        Self {
            tokens,
            client,
            world,
            changed: Arc::default(),
            kept: Arc::default(),
            until: Until::default(),
        }
    }

    /// The same for a call that sends no command after `until`.
    #[must_use]
    pub fn until(&self, until: Until) -> Self {
        Self {
            until,
            ..self.clone()
        }
    }

    /// Saves the login that a finished consent page grants, as `Tokens::exchange` does.
    pub async fn sign_in(&self, code: &str, callback: &str, verifier: &str) -> Done<()> {
        let login = self.tokens.exchange(code, callback, verifier, self.until);
        login.await
    }

    fn kept(&self) -> MutexGuard<'_, Kept> {
        self.kept.lock().unwrap_or_else(PoisonError::into_inner)
    }

    pub fn blocked(&self) -> Blocked {
        self.kept().blocked
    }

    /// Holds requests back for as long as someone else was told to, if that is longer.
    pub fn also_blocked(&self, other: Blocked) {
        let mut kept = self.kept();
        if other.until > kept.blocked.until {
            kept.blocked = other;
        }
    }

    async fn block(&self, seconds: f64, quota: bool) {
        let until = self.world.now().await + seconds;
        self.kept().blocked = Blocked { until, quota };
        self.changed.notify_one();
    }

    pub async fn get(&self, request: Request<'_>) -> Done<Value> {
        self.request(Method::GET, request).await
    }

    /// Sends one request. A read is made again once after a failure, and any request after a wait
    /// of up to two seconds that Spotify asked for, or with a new token when the old one was
    /// refused.
    pub async fn request(&self, method: Method, request: Request<'_>) -> Done<Value> {
        self.refuse_while_blocked().await?;
        let limits = &FACTS.limits;
        let read = method == Method::GET;
        let (mut force, mut refreshed, mut retried, mut waited) = (false, false, false, false);
        loop {
            let token = self.tokens.access(force).await?;
            force = false;
            let said = match self.send(&method, &request, &token).await {
                Ok(said) => said,
                Err(_) if read && !retried => {
                    retried = true;
                    self.world.sleep(limits.retry_delay_s).await;
                    continue;
                }
                Err(lost) => {
                    log::unanswered(&method, request.path, lost);
                    return Err(not_answered(lost, read));
                }
            };
            if said.status >= 400 {
                log::refused(&method, request.path, said.status, &error_of(&said).0);
            }
            match said.status {
                401 if refreshed => {
                    let step = names::step("login");
                    let words = say("login", "rejected", &[("step", &step)]);
                    return Err(Failed {
                        status: Some(401),
                        ..Failed::new(Kind::Expired, words)
                    });
                }
                401 => (refreshed, force) = (true, true),
                502..=504 if read && !retried => {
                    retried = true;
                    self.world.sleep(limits.retry_delay_s).await;
                }
                429 => {
                    let wait = self.limit_wait(&said).await?;
                    match wait {
                        Some(wait) if !waited && wait <= limits.max_retry_after_s => {
                            waited = true;
                            self.world.sleep(wait).await;
                        }
                        _ => {
                            self.block(wait.unwrap_or(limits.unknown_block_s), false)
                                .await;
                            return Err(limited(wait));
                        }
                    }
                }
                // A gateway gave up on the server behind it, which may still have run the command.
                502 | 504 if !read => return Err(Failed::uncertain()),
                _ => return parsed(&said),
            }
        }
    }

    async fn send(
        &self,
        method: &Method,
        request: &Request<'_>,
        token: &str,
    ) -> Result<Said, Lost> {
        let mut url = format!("{}{}", FACTS.api, request.path);
        if !request.query.is_empty() {
            url = format!("{url}?{}", text::query(&request.query));
        }
        let letter = Letter {
            method: method.clone(),
            url: &url,
            body: request
                .body
                .as_ref()
                .map(|body| ("application/json", body.to_string())),
            token: Some(token),
            until: (method != Method::GET).then_some(self.until),
        };
        net::send(&self.client, letter, FACTS.limits.silence_s, true).await
    }

    async fn refuse_while_blocked(&self) -> Done<()> {
        let blocked = self.blocked();
        let left = blocked.until - self.world.now().await;
        if left <= 0.0 {
            Ok(())
        } else if blocked.quota {
            Err(over_quota())
        } else {
            Err(limited(Some(left)))
        }
    }

    /// How long a 429 asks to wait, or `None` for one that says something odd. A used-up quota is a
    /// failure, as waiting does not help.
    async fn limit_wait(&self, said: &Said) -> Done<Option<f64>> {
        if error_of(said).0 == QUOTA {
            self.block(FACTS.limits.quota_block_s, true).await;
            return Err(over_quota());
        }
        let wait = if said.headers.contains_key(header::RETRY_AFTER) {
            retry_after(
                &text_of(&said.headers, header::RETRY_AFTER),
                self.world.wall().await,
            )
        } else {
            Some(FACTS.limits.default_retry_after_s)
        };
        Ok(wait.map(|wait| wait.min(FACTS.limits.max_block_s)))
    }

    /// Whether the login was granted all of `scopes`, or `None` when that is not known.
    pub fn granted(&self, scopes: &[String]) -> Option<bool> {
        let have = self.tokens.granted()?;
        Some(scopes.iter().all(|scope| have.contains(scope)))
    }

    /// The owner's Spotify user ID, asked once.
    pub async fn my_id(&self) -> Done<String> {
        let known = self.kept().my_id.clone();
        if !known.is_empty() {
            return Ok(known);
        }
        let me = self.get(Request::to("/me")).await?;
        let id = names::text(&obj(Some(&me)), "id").to_owned();
        self.kept().my_id.clone_from(&id);
        Ok(id)
    }

    pub async fn devices(&self) -> Done<Vec<Device>> {
        let found = self.get(Request::to("/me/player/devices")).await?;
        let listed = objs(found.get("devices")).into_iter();
        let usable = listed.filter(|device| {
            !names::text(device, "id").is_empty() && !is_true(device.get("is_restricted"))
        });
        Ok(usable
            .map(|device| Device {
                id: names::text(&device, "id").into(),
                name: names::text(&device, "name").into(),
                kind: names::text(&device, "type").into(),
                is_active: is_true(device.get("is_active")),
            })
            .collect())
    }

    pub async fn transfer(&self, device: &str, play: bool) -> Done<()> {
        let body = serde_json::json!({"device_ids": [device], "play": play});
        self.request(Method::PUT, Request::to("/me/player").body(body))
            .await
            .map(drop)
    }

    /// The playback state, or `None` when nothing plays anywhere. Without `additional_types` an
    /// episode would have no name.
    pub async fn player(&self) -> Done<Option<Item>> {
        let request = Request::to("/me/player").with("additional_types", "episode");
        let state = obj(Some(&self.get(request).await?));
        Ok((!state.is_empty()).then_some(state))
    }

    /// What plays, and what is queued after it. Spotify caps the list.
    pub async fn queue(&self) -> Done<(Option<Item>, Vec<Item>)> {
        let data = obj(Some(&self.get(Request::to("/me/player/queue")).await?));
        let current = obj(data.get("currently_playing"));
        Ok((
            (!current.is_empty()).then_some(current),
            objs(data.get("queue")),
        ))
    }

    /// One page of search hits, and how many entries Spotify returned, empty ones included.
    pub async fn search(&self, query: &str, kind: &str, offset: u64) -> Done<(Vec<Item>, u64)> {
        let request = Request::to("/search")
            .with("q", query)
            .with("type", kind)
            .with("limit", FACTS.limits.search_page)
            .with("offset", offset);
        let raw = obj(Some(&self.get(request).await?));
        let page = obj(raw.get(&format!("{kind}s")));
        Ok((objs(page.get("items")), count(page.get("items"))))
    }

    /// The owner's playlists, page after page.
    pub async fn my_playlists(&self) -> Done<Vec<Item>> {
        let limits = &FACTS.limits;
        let (mut found, mut offset) = (Vec::new(), 0);
        while found.len() < limits.playlists {
            let request = Request::to("/me/playlists")
                .with("limit", limits.playlist_page)
                .with("offset", offset);
            let page = obj(Some(&self.get(request).await?));
            let entries = page.get("items");
            found.extend(objs(entries));
            if !is_true(page.get("next")) || count(entries) == 0 {
                break;
            }
            offset += count(entries);
        }
        found.truncate(limits.playlists);
        Ok(found)
    }

    /// A page of the owner's saved songs, the newest first, and how many there are.
    pub async fn saved_tracks(&self, offset: usize) -> Done<(Vec<Item>, usize)> {
        let request = Request::to("/me/tracks")
            .with("limit", FACTS.limits.saved_page)
            .with("offset", offset);
        let page = obj(Some(&self.get(request).await?));
        let tracks = objs(page.get("items")).into_iter();
        let tracks = tracks.map(|item| obj(item.get("track")));
        let total = page.get("total").and_then(Value::as_u64).unwrap_or(0);
        Ok((
            tracks.filter(|track| is_true(track.get("uri"))).collect(),
            usize::try_from(total).unwrap_or(usize::MAX),
        ))
    }

    /// The owner's library, asked for again when it is older than `kept_s`.
    pub async fn library(&self, kept_s: f64) -> Done<Arc<Library>> {
        let now = self.world.now().await;
        {
            let kept = self.kept();
            let recent = kept.loaded_at.is_some_and(|at| now - at < kept_s);
            if let Some(library) = &kept.library
                && (recent || now < kept.retry_after)
            {
                return Ok(library.clone());
            }
        }
        Ok(self.load_library().await?.0)
    }

    /// Loads every part of the library, and says whether any of it came. A part that fails keeps
    /// what it had. A lost login is a failure.
    pub async fn load_library(&self) -> Done<(Arc<Library>, bool)> {
        let now = self.world.now().await;
        let mut loaded = false;
        for part in &FACTS.library {
            let request = Request {
                path: &part.path,
                query: part.query.iter().map(|(k, v)| (&**k, plain(v))).collect(),
                body: None,
            };
            let mut data = match self.get(request).await {
                Err(failed) if failed.is_login() => return Err(failed),
                Err(_) => continue,
                Ok(data) => obj(Some(&data)),
            };
            if !part.inside.is_empty() {
                data = obj(data.get(&part.inside));
            }
            let items = objs(data.get("items"));
            self.kept().parts.insert(part.part.clone(), items);
            loaded = true;
        }
        let mut kept = self.kept();
        let library = Arc::new(sorted(&kept.parts));
        kept.library = Some(library.clone());
        if loaded {
            (kept.loaded_at, kept.retry_after) = (Some(now), 0.0);
        } else {
            kept.retry_after = now + FACTS.limits.library_retry_s;
        }
        Ok((library, loaded))
    }
}

fn sorted(parts: &std::collections::HashMap<String, Vec<Item>>) -> Library {
    let part = |name: &str| parts.get(name).cloned().unwrap_or_default();
    let named = |item: &Item| is_true(item.get("uri"));
    let mut tracks = part("top_tracks");
    tracks.extend(part("recent").iter().map(|play| obj(play.get("track"))));
    tracks.retain(named);
    let mut artists = part("top_artists");
    artists.extend(part("followed"));
    artists.extend(tracks.iter().flat_map(|track| objs(track.get("artists"))));
    artists.retain(named);
    let albums = tracks.iter().map(|track| obj(track.get("album")));
    Library {
        albums: albums.filter(named).collect(),
        artists,
        tracks,
    }
}

fn plain(value: &Value) -> String {
    value
        .as_str()
        .map_or_else(|| value.to_string(), str::to_owned)
}

/// Whether Python takes a value for true: not null, false, 0 or empty.
pub fn is_true(value: Option<&Value>) -> bool {
    match value {
        None | Some(Value::Null) => false,
        Some(Value::Bool(value)) => *value,
        Some(Value::Number(value)) => value.as_f64() != Some(0.0),
        Some(Value::String(value)) => !value.is_empty(),
        Some(Value::Array(value)) => !value.is_empty(),
        Some(Value::Object(value)) => !value.is_empty(),
    }
}

fn count(value: Option<&Value>) -> u64 {
    let list = value.and_then(Value::as_array);
    list.map_or(0, |list| u64::try_from(list.len()).unwrap_or(u64::MAX))
}

fn not_answered(lost: Lost, read: bool) -> Failed {
    let name = match lost {
        Lost::Unreachable => "unreachable",
        _ if !read => return Failed::uncertain(),
        Lost::Slow => "slow",
        Lost::Broken => "failed",
    };
    Failed::new(Kind::Spotify, say("request", name, &[]))
}

fn limited(wait: Option<f64>) -> Failed {
    let step = names::step("no_retry");
    let words = match wait {
        None => say("request", "limit_unknown", &[("step", &step)]),
        Some(wait) => {
            let wait = names::wait(wait);
            say("request", "limit", &[("wait", &wait), ("step", &step)])
        }
    };
    Failed {
        status: Some(429),
        ..Failed::new(Kind::Spotify, words)
    }
}

fn over_quota() -> Failed {
    let step = names::step("no_retry");
    Failed {
        status: Some(429),
        reason: QUOTA.into(),
        ..Failed::new(Kind::Spotify, say("request", "quota", &[("step", &step)]))
    }
}

/// Reads a `Retry-After`: seconds or a date. `None` for a number that cannot be a wait.
fn retry_after(header: &str, now: f64) -> Option<f64> {
    if let Some(wait) = python_float(header) {
        return (wait.is_finite() && wait >= 0.0).then_some(wait);
    }
    Some(
        date(header.trim()).map_or(FACTS.limits.default_retry_after_s, |date| {
            (seconds_of(date) - now).max(0.0)
        }),
    )
}

/// A date in one of the three forms that HTTP has had.
fn date(text: &str) -> Option<Timestamp> {
    let old = |form| {
        let date = jiff::civil::DateTime::strptime(form, text).ok()?;
        TimeZone::UTC.to_timestamp(date).ok()
    };
    rfc2822::parse(text)
        .map(|date| date.timestamp())
        .ok()
        .or_else(|| old("%A, %d-%b-%y %H:%M:%S GMT"))
        .or_else(|| old("%a %b %e %H:%M:%S %Y"))
}

#[expect(clippy::cast_precision_loss, reason = "seconds since 1970 fit")]
fn seconds_of(date: Timestamp) -> f64 {
    date.as_second() as f64
}

/// `float(text)`: spaces around it, a `_` between two digits, and `inf` or `nan` in any case.
fn python_float(text: &str) -> Option<f64> {
    let text = text.trim_matches(text::is_space);
    let digit = |part: Option<char>| part.is_some_and(|c| c.is_ascii_digit());
    let parts: Vec<&str> = text.split('_').collect();
    let between = parts
        .windows(2)
        .all(|two| digit(two[0].chars().next_back()) && digit(two[1].chars().next()));
    if between {
        parts.concat().parse().ok()
    } else {
        None
    }
}

/// Spotify's reason, a bare code, and its message, which is its own text.
fn error_of(said: &Said) -> (String, String) {
    let body: Map<String, Value> = service::json(&said.body).unwrap_or_default();
    let error = obj(body.get("error"));
    let reason = names::text(&error, "reason");
    let is_code =
        (1..=40).contains(&reason.len()) && reason.bytes().all(|b| matches!(b, b'A'..=b'Z' | b'_'));
    (
        if is_code {
            reason.into()
        } else {
            String::new()
        },
        text::cut(names::text(&error, "message").into(), FACTS.limits.detail),
    )
}

fn parsed(said: &Said) -> Done<Value> {
    if said.status < 400 {
        if said.status == 204 || said.body.is_empty() {
            return Ok(Value::Null);
        }
        return Ok(service::json(&said.body).unwrap_or_default());
    }
    let (reason, message) = error_of(said);
    let folded = names::folded(&message);
    let failed = |kind, words| Failed {
        status: Some(said.status),
        reason: reason.clone(),
        ..Failed::new(kind, words)
    };
    let body = String::from_utf8_lossy(&said.body);
    if reason == NO_DEVICE
        || said.status == 404 && (body.contains(NO_DEVICE) || folded.contains("no active device"))
    {
        return Err(failed(Kind::NoDevice, say("request", "no_device", &[])));
    }
    if said.status == 403 && folded.contains(RESTRICTED) {
        return Err(failed(Kind::Spotify, say("request", "restricted", &[])));
    }
    if message.is_empty() {
        return Err(failed(Kind::Spotify, say("request", "undone", &[])));
    }
    let words = say("request", "refused", &[("message", &message)]);
    Err(Failed {
        outside: true,
        ..failed(Kind::Spotify, words)
    })
}

/// The device named `preferred`, else the active one, else a computer, else any.
pub fn pick_device<'a>(devices: &'a [Device], preferred: &str) -> Option<&'a Device> {
    let wanted = names::folded(preferred);
    let named = |device: &&Device| !preferred.is_empty() && names::folded(&device.name) == wanted;
    devices
        .iter()
        .find(named)
        .or_else(|| devices.iter().find(|device| device.is_active))
        .or_else(|| {
            let computer = |device: &&Device| names::folded(&device.kind) == "computer";
            devices.iter().find(computer)
        })
        .or_else(|| devices.first())
}
